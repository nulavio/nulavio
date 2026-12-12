"""A stand-in for secret-tool (Secret Service CLI), for tests: items kept in the JSON file NV_FAKE_KEYRING.

Write FAKE_SECRET_TOOL.format(python=sys.executable) to an executable file and point
NULAVIO_SECRET_TOOL at it. Only artificial secrets are ever stored. As the real one, `clear` exits 1 without a word
when it removed nothing (#968).
"""

FAKE_SECRET_TOOL = """#!{python} -I
import json, os, sys
store = os.environ["NV_FAKE_KEYRING"]
items = json.load(open(store)) if os.path.exists(store) else []
cmd, rest = sys.argv[1], sys.argv[2:]
if cmd == "store":
    rest = rest[1:]
attrs = dict(zip(rest[::2], rest[1::2]))
if cmd == "store":
    items = [i for i in items if i["attrs"] != attrs] + [{{"attrs": attrs, "secret": sys.stdin.read()}}]
elif cmd == "lookup":
    match = [i for i in items if i["attrs"] == attrs]
    if not match:
        sys.exit(1)
    sys.stdout.write(match[0]["secret"])
elif cmd == "clear":
    kept = [i for i in items if i["attrs"] != attrs]
    removed, items = len(kept) < len(items), kept
open(store, "w").write(json.dumps(items))
if cmd == "clear" and not removed:
    sys.exit(1)  # as libsecret's secret-tool (0.20.5 to 0.21.8.2): nothing removed, nothing said
"""
