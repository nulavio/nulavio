"""A protection of a plain profile (storage.encrypt_existing) stopped at a chosen point, for the tests of what the next
use of the profile does with it: tests/unit/test_vault_storage.py (the launcher) and
tests/integration/test_profile_chooser.py (the engine's chooser, #1023).

Written to a file and run as `python3 <file> <launcher dir> <profile folder> <how> <password> [<go file>]`; <how> is
one of kill-before-rename, kill-after-rename (the files in staging, no key yet), kill-before-volume,
kill-mid-copy (SIGKILL with the volume mounted at P), term-mid-copy, kill-after-copy, or none.
"""

INTERRUPTED_MIGRATION = """
import os, shutil, signal, sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from nulavio_launcher.vault import storage
from nulavio_launcher.vault.core import Vault
path, how, password = Path(sys.argv[2]), sys.argv[3], sys.argv[4]
vault = Vault.create(storage.Container(path).vault_path)
vault.add_password(password, {"ops": 1, "mem": 8 * 1024 * 1024})
copied = []
real_copy, real_remove, real_rename, real_init = shutil.copy2, storage._remove_tree, os.rename, storage.Container.init
real_setxattr = os.setxattr
def stamp(folder, key, value, *args, **kwargs):
    if how == "kill-before-records":
        os.kill(os.getpid(), signal.SIGKILL)
    real_setxattr(folder, key, value, *args, **kwargs)
    if how == "kill-after-root-record" and folder == storage.Container(path).root:
        os.kill(os.getpid(), signal.SIGKILL)
os.setxattr = stamp
def rename(source, target, *args, **kwargs):
    if how == "kill-before-rename" and str(target).endswith(".plaintext-migrating"):
        os.kill(os.getpid(), signal.SIGKILL)
    done = real_rename(source, target, *args, **kwargs)
    if how == "kill-after-rename" and str(target).endswith(".plaintext-migrating"):  # no key file yet (#1023)
        os.kill(os.getpid(), signal.SIGKILL)
    return done
def init(self, vault):
    if how == "kill-before-volume":  # the key file is saved, the volume is not made yet (#411)
        os.kill(os.getpid(), signal.SIGKILL)
    real_init(self, vault)
    if how == "kill-after-volume":
        os.kill(os.getpid(), signal.SIGKILL)
os.rename, storage.Container.init = rename, init
if len(sys.argv) > 5:  # two runs at once: say "ready", then wait for the parent's word
    import time
    go = Path(sys.argv[5])
    go.with_name(f"{go.name}.{os.getpid()}").write_text("")
    while not go.exists():
        time.sleep(0.01)
def copy(*args, **kwargs):
    copied.append(args[0])
    if len(copied) == 3 and how in ("kill-mid-copy", "term-mid-copy"):
        os.kill(os.getpid(), signal.SIGKILL if how == "kill-mid-copy" else signal.SIGTERM)
    return real_copy(*args, **kwargs)
def remove_tree(target, *args, **kwargs):  # the staged folder's deletion, once the copy is marked complete (#991)
    if how == "kill-after-copy" and str(target).endswith(".plaintext-migrating"):
        os.kill(os.getpid(), signal.SIGKILL)
    return real_remove(target, *args, **kwargs)
shutil.copy2, storage._remove_tree = copy, remove_tree
storage.encrypt_existing(path, vault)
"""
