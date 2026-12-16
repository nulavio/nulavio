"""scripts/release/run_integration.sh in its container mode, run on a copy of the script with a stand-in for podman: no
image is built, no container or engine runs, nothing outside the test's temporary directory is made."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
IMAGE = "fedora-release-itest"


class ContainerMountTest(unittest.TestCase):
    # Records its arguments and runs nothing. The log's path comes from the environment, so no character of TMPDIR
    # reaches shell source (#892).
    PODMAN = '#!/bin/sh\nprintf "%s\\n" "$@" >> "$RUN_INTEGRATION_TEST_PODMAN_LOG"\n'

    def scaffold(self, tmp: Path, checkout: str = "repo") -> tuple[Path, Path, Path, dict]:
        """A checkout with the script and the image's Containerfile, a built tree, and an environment with the podman
        stand-in first in PATH and none of the caller's NULAVIO_ variables (NULAVIO_ASAN_LOG_DIR would make a
        directory on the host)."""
        repo = tmp / checkout
        (repo / "scripts" / "release").mkdir(parents=True)
        script = repo / "scripts" / "release" / "run_integration.sh"
        shutil.copyfile(ROOT / "scripts" / "release" / "run_integration.sh", script)
        (repo / "ci" / "containers").mkdir(parents=True)
        (repo / "ci" / "containers" / f"{IMAGE}.Containerfile").write_text("FROM scratch\n", encoding="utf-8")
        bin_dir = tmp / "bin"
        bin_dir.mkdir(exist_ok=True)
        (bin_dir / "podman").write_text(self.PODMAN, encoding="utf-8")
        (bin_dir / "podman").chmod(0o755)
        path = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"
        if shutil.which("podman", path=path) != str(bin_dir / "podman"):
            self.skipTest(f"PATH cannot put the podman stand-in in {bin_dir} first (TMPDIR has a {os.pathsep!r}?)")
        log = tmp / "podman.args"
        env = {
            **{k: v for k, v in os.environ.items() if not k.startswith("NULAVIO_")},
            "PATH": path,
            "NULAVIO_INTEGRATION_IMAGE": IMAGE,
            "RUN_INTEGRATION_TEST_PODMAN_LOG": str(log),
        }
        return script, self.install(tmp / "install"), log, env

    @staticmethod
    def install(where: Path) -> Path:
        where.mkdir(parents=True, exist_ok=True)
        (where / "nulavio").write_text("#!/bin/sh\n", encoding="utf-8")
        (where / "nulavio").chmod(0o755)
        return where

    @staticmethod
    def run_script(script: Path, install: Path, env: dict) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(script), str(install)], env=env, capture_output=True, text=True, check=False, timeout=30
        )

    def test_clean_paths_are_mounted_as_before(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory).resolve()  # the runner mounts resolved paths: a TMPDIR behind a link is fine
            script, install, log, env = self.scaffold(tmp)
            artifacts, asan = tmp / "artifacts", tmp / "asan"
            env |= {"NULAVIO_TEST_ARTIFACTS": str(artifacts), "NULAVIO_ASAN_LOG_DIR": str(asan)}
            done = self.run_script(script, install, env)
            self.assertEqual(done.returncode, 0, done.stderr)
            args = log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(args[:2], ["build", "-q"])
            run = args[args.index("run") :]
            for mount in (
                f"{script.parents[2]}:/src:ro",
                f"{install}:/opt/nulavio-built:ro",
                f"{artifacts}:/artifacts",
                f"{asan}:/asan",
            ):
                self.assertEqual(run[run.index(mount) - 1], "-v", mount)
            self.assertTrue(artifacts.is_dir() and asan.is_dir())
            # The container is told which image it is: the site's captures name it in their provenance (#908).
            named = f"NULAVIO_INTEGRATION_IMAGE={IMAGE}"
            self.assertEqual(run[run.index(named) - 1], "-e", named)

    def test_a_path_with_a_colon_is_refused_before_anything_is_built_or_made(self):
        """#891: `podman run -v src:dst` splits at ':', so such a path would be refused by podman or read as another
        field. The runner refuses it first, naming it."""
        for case in ("checkout", "install", "artifacts", "asan"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                tmp = Path(directory)
                script, install, log, env = self.scaffold(tmp, "re:po" if case == "checkout" else "repo")
                artifacts, asan = tmp / "artifacts", tmp / "asan"
                if case == "install":
                    install = self.install(tmp / "in:stall")
                elif case == "artifacts":
                    artifacts = tmp / "art:ifacts" / "run"
                elif case == "asan":
                    asan = tmp / "as:an" / "logs"
                env |= {"NULAVIO_TEST_ARTIFACTS": str(artifacts), "NULAVIO_ASAN_LOG_DIR": str(asan)}
                done = self.run_script(script, install, env)
                self.assertEqual(done.returncode, 2, done.stderr)
                named = {"checkout": "re:po", "install": "in:stall", "artifacts": "art:ifacts/run", "asan": "as:an/logs"}
                self.assertIn(f"/{named[case]} has a ':', which podman's -v cannot mount", done.stderr)
                self.assertFalse(log.exists(), done.stderr)  # not even the image was built
                # Neither directory was made, the one with the colon included.
                expected = {"bin", script.parents[2].name, "install", install.name}
                self.assertEqual(sorted(p.name for p in tmp.iterdir()), sorted(expected))

    def test_a_clean_named_link_to_a_path_with_a_colon_is_refused_by_its_resolved_path(self):
        """#1540: the runner resolves the install directory and the two directories before it checks them, so a link
        whose own name is clean but whose target has a ':' is refused too, naming the target, and nothing is made in
        it. (The checkout is mounted by the path the script was run from, not resolved, so a link to it mounts as is.)"""
        for case in ("install", "artifacts", "asan"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                tmp = Path(directory)
                script, install, log, env = self.scaffold(tmp)
                artifacts, asan = tmp / "artifacts", tmp / "asan"
                target = tmp / "ta:rget"
                if case == "install":
                    self.install(target)
                    install = tmp / "linked"
                else:
                    target.mkdir()
                    if case == "artifacts":
                        artifacts = tmp / "linked" / "run"
                    else:
                        asan = tmp / "linked" / "logs"
                (tmp / "linked").symlink_to(target, target_is_directory=True)
                env |= {"NULAVIO_TEST_ARTIFACTS": str(artifacts), "NULAVIO_ASAN_LOG_DIR": str(asan)}
                done = self.run_script(script, install, env)
                self.assertEqual(done.returncode, 2, done.stderr)
                named = {"install": "ta:rget", "artifacts": "ta:rget/run", "asan": "ta:rget/logs"}[case]
                self.assertIn(f"/{named} has a ':', which podman's -v cannot mount", done.stderr)
                self.assertFalse(log.exists(), done.stderr)  # not even the image was built
                # Nothing was made, in the link's target or beside it.
                expected = {"bin", script.parents[2].name, "install", "linked", "ta:rget"}
                self.assertEqual(sorted(p.name for p in tmp.iterdir()), sorted(expected))
                self.assertEqual(sorted(p.name for p in target.iterdir()), ["nulavio"] if case == "install" else [])

    def test_the_host_mode_mounts_nothing_and_is_not_checked(self):
        """Without NULAVIO_INTEGRATION_IMAGE the suite runs on this host: no path is mounted, so none is refused. The
        runner then execs tests/run.py, which this checkout's stub answers instead of running the suite."""
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            script, _install, log, env = self.scaffold(tmp)
            install = self.install(tmp / "in:stall")
            run = script.parents[2] / "tests" / "run.py"
            run.parent.mkdir()
            run.write_text("import sys\nprint('stub', *sys.argv[1:])\n", encoding="utf-8")
            env.pop("NULAVIO_INTEGRATION_IMAGE")
            done = self.run_script(script, install, env)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(done.stdout, "stub integration test*.py\n")
            self.assertFalse(log.exists())


if __name__ == "__main__":
    unittest.main()
