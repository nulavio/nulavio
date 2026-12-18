#!/usr/bin/env bash
# Create, once, what CI needs to sign releases with the key held in AWS KMS:
#
# - the IAM role nulavio-release-signing, which only a GitHub Actions job of
#   nulavio/nulavio running in the `release` environment can assume (OIDC);
# - the KMS key alias/nulavio-release: RSA_4096, SIGN_VERIFY, origin EXTERNAL
#   (empty until scripts/release/kms_import_key.py imports the release key);
# - the KMS key alias/nulavio-companion, the same kind, for the Companion's APK (ADR 0014;
#   imported with kms_import_key.py --pkcs8);
# - the role's only permission: Sign, GetPublicKey and DescribeKey on those two keys.
#
#   AWS_PROFILE=lombello-dev AWS_REGION=us-east-1 scripts/release/kms_setup.sh [--check]
#
# --check only reads (#1575): run it before starting a release run. It exits 1,
# naming each difference, when GitHub's OIDC provider is missing or does not
# accept sts.amazonaws.com, when the role's trust policy or its permission is not
# the reviewed file in ci/aws/ (or the role has any other policy or a permissions boundary), or when a key is missing, not enabled, not the
# kind above, has another key policy or is not the published key; and when the `release` environment's
# variables (read with gh) do not name that key, that role and that region.
# Nothing is created or changed.
#
# Reads before it writes: what exists is kept and checked, not replaced. The
# policies are in ci/aws/ (reviewed in git); the key policy lets only that role
# and the account's administrator SSO roles sign, and only with
# RSASSA_PKCS1_V1_5_SHA_256. GitHub's OIDC provider must already exist in the
# account. Prints the ARNs for the `release` environment's variables.
set -euo pipefail
shopt -s inherit_errexit  # ensure_key runs in $(…): a failed create-alias must stop the script

case $# in
    0) mode=setup ;;
    1) [[ $1 == --check ]] || { echo "usage: kms_setup.sh [--check]" >&2; exit 2; }; mode=check ;;
    *) echo "usage: kms_setup.sh [--check]" >&2; exit 2 ;;
esac
: "${AWS_PROFILE:?set AWS_PROFILE explicitly}" "${AWS_REGION:?set AWS_REGION explicitly}"
# No pager: on a terminal the AWS CLI would otherwise wait in less for a keypress.
AWS_PAGER=
export AWS_PROFILE AWS_REGION AWS_PAGER
repo_root=$(cd "$(dirname "$0")/../.." && pwd)
policies=$repo_root/ci/aws
role=nulavio-release-signing
alias=alias/nulavio-release
companion_alias=alias/nulavio-companion
repo=nulavio/nulavio
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

account=$(aws sts get-caller-identity --query Account --output text)
render() { sed -e "s|__ACCOUNT__|$account|g" -e "s|__ROLE__|$role|g" -e "s|__KEY_ARN__|${key_arn:-}|g" -e "s|__COMPANION_KEY_ARN__|${companion_arn:-}|g" "$policies/$1" >"$work/$1"; }

same_json() { python3 -I -c 'import json, sys; sys.exit(json.load(open(sys.argv[1])) != json.load(open(sys.argv[2])))' "$1" "$2"; }

# The key that signs must be the published one, as openpgp_sign.py and apk_sign.py require at signing:
# the release key's RSA numbers in nulavio-packages.asc, the Companion's in its certificate.
same_public_key() {  # <file with KMS's base64 SubjectPublicKeyInfo> <published key, relative to the repository>
    python3 -I - "$1" "$repo_root" "$2" <<'PY'
import base64, sys
from pathlib import Path
root = Path(sys.argv[2])
sys.path.insert(0, str(root / "scripts" / "release"))
import apk_sign, openpgp_sign
live = openpgp_sign.der_rsa_public_key(base64.b64decode(Path(sys.argv[1]).read_text(encoding="ascii").strip()))
published = (root / sys.argv[3]).read_bytes()
if sys.argv[3].endswith(".asc"):
    key = openpgp_sign.primary_key(published)
    want = (key.modulus, key.exponent)
else:
    want = apk_sign.certificate_key(published)[1:]
sys.exit(live != want)
PY
}

if [[ $mode == check ]]; then
    # Read only: every aws call below is a get or a describe. Each difference is named; the exit status is 1
    # if there is any, so a release run is not started on an account that would refuse its sign job.
    problems=0
    problem() { echo "kms_setup --check: $*" >&2; problems=$((problems + 1)); }
    provider=arn:aws:iam::$account:oidc-provider/token.actions.githubusercontent.com
    if audience=$(aws iam get-open-id-connect-provider --open-id-connect-provider-arn "$provider" \
        --query "contains(ClientIDList, 'sts.amazonaws.com')" --output text 2>"$work/err"); then
        [[ $audience == True ]] || problem "GitHub's OIDC provider does not accept the audience sts.amazonaws.com"
    else
        problem "GitHub's OIDC provider is missing in account $account (or cannot be read): $(head -c 300 "$work/err")"
    fi
    render release-signing-trust.json
    render release-key-policy.json
    if aws iam get-role --role-name "$role" --query Role.AssumeRolePolicyDocument --output json >"$work/trust-live.json" 2>"$work/err"; then
        same_json "$work/trust-live.json" "$work/release-signing-trust.json" ||
            problem "role $role's trust policy is not ci/aws/release-signing-trust.json"
        # A permissions boundary caps what every policy grants: one could take kms:Sign away unseen.
        boundary=$(aws iam get-role --role-name "$role" --query Role.PermissionsBoundary.PermissionsBoundaryArn --output text) ||
            boundary="(cannot be read)"
        [[ $boundary == None ]] || problem "role $role has a permissions boundary: $boundary"
    else
        problem "role $role is missing (or cannot be read): $(head -c 300 "$work/err")"
    fi
    for name in "$alias" "$companion_alias"; do
        if ! aws kms describe-key --key-id "$name" --output text \
            --query '[KeyMetadata.Arn, KeyMetadata.KeySpec, KeyMetadata.KeyUsage, KeyMetadata.Origin, KeyMetadata.KeyState]' \
            >"$work/key" 2>"$work/err"; then
            problem "key $name is missing (or cannot be read): $(head -c 300 "$work/err")"
            continue
        fi
        read -r arn spec usage origin state <"$work/key"
        if [[ $name == "$alias" ]]; then key_arn=$arn; else companion_arn=$arn; fi
        [[ $spec == RSA_4096 && $usage == SIGN_VERIFY && $origin == EXTERNAL ]] ||
            problem "key $name is $spec $usage $origin, not an RSA_4096 SIGN_VERIFY key with imported material"
        [[ $state == Enabled ]] || problem "key $name is $state, not Enabled"
        if [[ $name == "$alias" ]]; then published=site/keys/nulavio-packages.asc; else published=site/keys/nulavio-companion.der; fi
        if ! { aws kms get-public-key --key-id "$arn" --query PublicKey --output text >"$work/public" 2>/dev/null &&
            same_public_key "$work/public" "$published"; }; then
            problem "key $name's public key is not the one in $published (or cannot be read)"
        fi
        if ! { aws kms get-key-policy --key-id "$arn" --policy-name default --query Policy --output text \
            >"$work/key-policy-live.json" 2>/dev/null && same_json "$work/key-policy-live.json" "$work/release-key-policy.json"; }; then
            problem "key $name's key policy is not ci/aws/release-key-policy.json (or cannot be read)"
        fi
    done
    # sign-with-release-key is the role's only permission: another inline or attached policy would widen it.
    if aws iam list-role-policies --role-name "$role" --query PolicyNames --output text >"$work/inline" 2>/dev/null &&
        aws iam list-attached-role-policies --role-name "$role" --query 'AttachedPolicies[].PolicyArn' --output text \
            >"$work/attached" 2>/dev/null; then
        # None at all is named below, where sign-with-release-key is read.
        [[ $(<"$work/inline") == @(|sign-with-release-key) ]] ||
            problem "role $role's inline policies are '$(tr '\t' ' ' <"$work/inline")', not only sign-with-release-key"
        [[ -z $(<"$work/attached") ]] ||
            problem "role $role has attached policies: $(tr '\t' ' ' <"$work/attached")"
    else
        problem "role $role's policies cannot be listed"
    fi
    # Read whether or not both keys were found, so a missing permission is named in the same run.
    if ! aws iam get-role-policy --role-name "$role" --policy-name sign-with-release-key --query PolicyDocument \
        --output json >"$work/role-policy-live.json" 2>"$work/err"; then
        problem "role $role's permission sign-with-release-key is missing (or cannot be read): $(head -c 300 "$work/err")"
    elif [[ -z ${key_arn:-} || -z ${companion_arn:-} ]]; then
        problem "role $role's permission sign-with-release-key was not compared: a key above is missing"
    else
        render release-signing-role-policy.json
        same_json "$work/role-policy-live.json" "$work/release-signing-role-policy.json" ||
            problem "role $role's permission sign-with-release-key is not ci/aws/release-signing-role-policy.json"
    fi
    # The release workflow takes the key, the role and the region from the `release` environment's variables, not
    # from the alias: a key made again (a new ARN) behind the same alias must be in them too.
    if gh variable list --env release -R "$repo" --json name,value >"$work/variables.json" 2>"$work/err"; then
        # Compared in Python, byte for byte: a value with a trailing newline is another ARN to the workflow.
        python3 -I - "$work/variables.json" "NULAVIO_KMS_KEY_ARN=${key_arn:-}" \
            "NULAVIO_SIGNING_ROLE_ARN=arn:aws:iam::$account:role/$role" "NULAVIO_AWS_REGION=$AWS_REGION" \
            >"$work/variables-wrong" <<'PY'
import json, sys
have = {v["name"]: v["value"] for v in json.load(open(sys.argv[1], encoding="utf-8"))}
for pair in sys.argv[2:]:
    name, _, want = pair.partition("=")
    if want and have.get(name) != want:  # no want: that key is missing, and named above
        print(f"the release environment's {name} is {have.get(name)!r}, not {want!r}")
PY
        while IFS= read -r line; do problem "$line"; done <"$work/variables-wrong"
    else
        problem "the release environment's variables of $repo cannot be read with gh: $(head -c 300 "$work/err")"
    fi
    if ((problems)); then
        echo "kms_setup --check: $problems problem(s); a release run's sign job would fail or sign with what was not reviewed" >&2
        exit 1
    fi
    echo "kms_setup --check: account $account is ready to sign (OIDC provider, role $role, $alias, $companion_alias)"
    exit 0
fi

aws iam get-open-id-connect-provider \
    --open-id-connect-provider-arn "arn:aws:iam::$account:oidc-provider/token.actions.githubusercontent.com" >/dev/null ||
    { echo "kms_setup: GitHub's OIDC provider is missing in account $account" >&2; exit 1; }

render release-signing-trust.json
if aws iam get-role --role-name "$role" >/dev/null 2>&1; then
    # Never rewritten here, but compared: a wider subject left in the account would go unnoticed otherwise (#326).
    aws iam get-role --role-name "$role" --query Role.AssumeRolePolicyDocument --output json >"$work/trust-live.json"
    same_json "$work/trust-live.json" "$work/release-signing-trust.json" ||
        { echo "kms_setup: role $role's trust policy is not ci/aws/release-signing-trust.json; update one of them" >&2; exit 1; }
    echo "role $role exists: trust policy is ci/aws/release-signing-trust.json"
else
    aws iam create-role --role-name "$role" --max-session-duration 3600 \
        --description "Nulavio: GitHub Actions release environment signs with the release key in KMS" \
        --assume-role-policy-document "file://$work/release-signing-trust.json" \
        --tags Key=project,Value=nulavio >/dev/null
    echo "role $role created"
fi

# One empty, imported-material RSA_4096 key per alias, with the same key policy: create it if it is
# missing, then check what is there.
ensure_key() {
    local name=$1 description=$2 arn spec usage origin state
    arn=$(aws kms describe-key --key-id "$name" --query KeyMetadata.Arn --output text 2>/dev/null || true)
    if [[ -n $arn && $arn != None ]]; then
        echo "key $name exists: $arn" >&2
    else
        render release-key-policy.json
        # The role was just created: IAM can take a few seconds before KMS accepts it in a policy.
        for attempt in 1 2 3 4 5 6; do
            arn=$(aws kms create-key --key-spec RSA_4096 --key-usage SIGN_VERIFY --origin EXTERNAL \
                --description "$description" \
                --policy "file://$work/release-key-policy.json" --tags TagKey=project,TagValue=nulavio \
                --query KeyMetadata.Arn --output text 2>"$work/err") && break
            grep -q MalformedPolicyDocument "$work/err" && [[ $attempt -lt 6 ]] || { cat "$work/err" >&2; exit 1; }
            sleep 10
        done
        aws kms create-alias --alias-name "$name" --target-key-id "$arn"
        echo "key $name created: $arn" >&2
    fi
    read -r spec usage origin state < <(aws kms describe-key --key-id "$arn" \
        --query '[KeyMetadata.KeySpec, KeyMetadata.KeyUsage, KeyMetadata.Origin, KeyMetadata.KeyState]' --output text)
    echo "key $name: $spec $usage $origin $state" >&2
    [[ $spec == RSA_4096 && $usage == SIGN_VERIFY && $origin == EXTERNAL ]] ||
        { echo "kms_setup: $name is not an RSA_4096 SIGN_VERIFY key with imported material" >&2; exit 1; }
    printf '%s\n' "$arn"
}

key_arn=$(ensure_key "$alias" "Nulavio release signing key 298A9093BAABB26F79BB29F4BF47E5FA9EDB8DB1 (imported)")
# ADR 0014: the Companion's APK is signed with a key of its own, held the same way.
companion_arn=$(ensure_key "$companion_alias" "Nulavio Companion APK signing key, RSA 4096 (imported; ADR 0014)")

render release-signing-role-policy.json
aws iam put-role-policy --role-name "$role" --policy-name sign-with-release-key \
    --policy-document "file://$work/release-signing-role-policy.json"

# The Companion's key needs no variable: sign_companion.sh signs with alias/nulavio-companion,
# which the role policy rendered above allows by the ARN found for it.
cat <<EOF

GitHub environment "release" variables:
  NULAVIO_KMS_KEY_ARN=$key_arn
  NULAVIO_SIGNING_ROLE_ARN=arn:aws:iam::$account:role/$role
  NULAVIO_AWS_REGION=$AWS_REGION
EOF
