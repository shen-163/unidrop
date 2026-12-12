# SPDX-License-Identifier: GPL-2.0-only
"""Distribution: the scripts must produce trees the program can actually run.

These build real archives and install into a temporary prefix, then run the
program from there. That is the check that matters — a packaging script that
produces a file nobody can run is worse than no packaging.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGING = ROOT / "packaging"


def run(argv, **kwargs):
    environment = {k: v for k, v in os.environ.items()}
    environment.update(kwargs.pop("env", {}))
    return subprocess.run(argv, capture_output=True, text=True,
                          env=environment, timeout=300, **kwargs)


class ScriptsPoseNoSyntaxErrors(unittest.TestCase):
    def test_every_shell_script_parses(self):
        scripts = sorted(PACKAGING.glob("*.sh"))
        self.assertTrue(scripts)
        for script in scripts:
            done = run(["sh", "-n", str(script)])
            self.assertEqual(done.returncode, 0, f"{script}: {done.stderr}")

    def test_every_python_file_compiles(self):
        for path in sorted((ROOT / "src").rglob("*.py")):
            done = run([sys.executable, "-m", "py_compile", str(path)])
            self.assertEqual(done.returncode, 0, f"{path}: {done.stderr}")


class BundleTest(unittest.TestCase):
    """Build the tarball, unpack it, run it."""

    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.out = Path(cls.temporary.name) / "dist"
        cls.environment = {
            "OUT": str(cls.out),
            "XDG_CONFIG_HOME": str(Path(cls.temporary.name) / "config"),
            "XDG_STATE_HOME": str(Path(cls.temporary.name) / "state"),
            "XDG_CACHE_HOME": str(Path(cls.temporary.name) / "cache"),
            "XDG_DOWNLOAD_DIR": str(Path(cls.temporary.name) / "downloads"),
        }
        cls.done = run(["sh", str(PACKAGING / "build.sh")], env=cls.environment)

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def test_the_build_succeeds(self):
        self.assertEqual(self.done.returncode, 0, self.done.stderr)
        self.assertIn("built unidrop", self.done.stdout)

    def test_a_tarball_is_produced(self):
        archives = list(self.out.glob("unidrop-*.tar.gz"))
        self.assertEqual(len(archives), 1, self.done.stdout)

    def test_the_tarball_holds_the_program_and_a_launcher(self):
        archive = next(self.out.glob("unidrop-*.tar.gz"))
        with tarfile.open(archive) as tar:
            names = tar.getnames()
        root = names[0].split("/")[0]
        self.assertIn(f"{root}/bin/unidrop", names)
        self.assertIn(f"{root}/lib/unidrop/cli.py", names)
        self.assertIn(f"{root}/unidrop.desktop", names)

    def test_the_unpacked_tree_runs(self):
        archive = next(self.out.glob("unidrop-*.tar.gz"))
        with tempfile.TemporaryDirectory() as work:
            with tarfile.open(archive) as tar:
                tar.extractall(work)
            root = next(Path(work).iterdir())
            done = run([str(root / "bin" / "unidrop"), "version"],
                       env=self.environment)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("unidrop", done.stdout)

            done = run([str(root / "bin" / "unidrop"), "paths"],
                       env=self.environment)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn(str(root), done.stdout)

    def test_the_7z_is_produced_when_the_tool_exists(self):
        if shutil.which("7z") is None:
            self.skipTest("no 7z on this machine")
        archives = list(self.out.glob("unidrop-*.7z"))
        self.assertEqual(len(archives), 1)

    def test_a_self_extracting_bundle_is_produced_without_appimagetool(self):
        if shutil.which("appimagetool") is not None:
            self.skipTest("appimagetool is installed; a real AppImage is built")
        bundles = list(self.out.glob("unidrop-*.run"))
        self.assertEqual(len(bundles), 1)
        self.assertTrue(os.access(bundles[0], os.X_OK))


class InstallTest(unittest.TestCase):
    """install.sh --prefix, run it, uninstall it."""

    def test_install_run_and_uninstall(self):
        with tempfile.TemporaryDirectory() as work:
            prefix = Path(work) / "prefix"
            environment = {
                "XDG_CONFIG_HOME": str(Path(work) / "config"),
                "XDG_STATE_HOME": str(Path(work) / "state"),
                "XDG_CACHE_HOME": str(Path(work) / "cache"),
                "XDG_DOWNLOAD_DIR": str(Path(work) / "downloads"),
            }
            done = run(["sh", str(PACKAGING / "install.sh"), "--prefix", str(prefix)],
                       env=environment)
            self.assertEqual(done.returncode, 0, done.stderr)
            launcher = prefix / "bin" / "unidrop"
            self.assertTrue(launcher.is_file())

            version = run([str(launcher), "version"], env=environment)
            self.assertEqual(version.returncode, 0, version.stderr)

            paths = run([str(launcher), "paths"], env=environment)
            self.assertIn(str(prefix), paths.stdout)

            desktop = prefix / "share" / "applications" / "unidrop.desktop"
            self.assertTrue(desktop.is_file())
            self.assertIn(f"Exec={launcher}", desktop.read_text())

            done = run(["sh", str(PACKAGING / "install.sh"), "--prefix", str(prefix),
                        "--uninstall"], env=environment)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertFalse(launcher.exists())


if __name__ == "__main__":
    unittest.main()
