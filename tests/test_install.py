"""Install the operator command in a temporary folder, with only a fake Docker on PATH."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class InstallTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name) / "Adam checkout"
        self.cli = self.folder / "deploy" / "agents.py"
        self.cli.parent.mkdir(parents=True)
        self.cli.write_text("#!/bin/sh\necho operator\n")
        self.cli.chmod(0o755)
        self.install = self.folder / "install.sh"
        shutil.copy(Path(__file__).resolve().parents[1] / "install.sh", self.install)
        self.bin = self.folder / "my bin"
        self.target = self.bin / "adam"
        self.tools = self.folder / "tools"
        self.tools.mkdir()
        for program in ("bash", "dirname", "mkdir", "ln"):
            executable = shutil.which(program)
            assert executable
            (self.tools / program).symlink_to(executable)
        (self.tools / "python3").symlink_to(sys.executable)
        self.docker = self.tools / "docker"
        self.docker.write_text('#!/bin/sh\n[ "$*" = info ]\n')
        self.docker.chmod(0o755)

    def install_command(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [self.install, "--bin-dir", self.bin],
            env={"PATH": os.pathsep.join(map(str, (self.bin, self.tools)))},
            capture_output=True, text=True,
        )

    def test_links_the_checkout_and_can_run_again(self) -> None:
        for _ in range(2):
            result = self.install_command()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("adam create one", result.stdout)
            self.assertTrue(self.target.is_symlink())
            self.assertTrue(self.target.samefile(self.cli))

    def test_leaves_existing_files_and_dangling_links_alone(self) -> None:
        self.bin.mkdir()
        self.target.write_text("mine")
        self.assertNotEqual(self.install_command().returncode, 0)
        self.assertEqual(self.target.read_text(), "mine")
        self.target.unlink()
        self.target.symlink_to("missing")
        self.assertNotEqual(self.install_command().returncode, 0)
        self.assertEqual(self.target.readlink(), Path("missing"))

    def test_checks_docker_before_making_a_link(self) -> None:
        self.docker.write_text("#!/bin/sh\nexit 1\n")
        result = self.install_command()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("docker info", result.stderr)
        self.docker.unlink()
        result = self.install_command()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("install Docker", result.stderr)
        self.assertFalse(self.bin.exists())

    def test_reports_the_python_requirement(self) -> None:
        (self.tools / "python3").unlink()
        result = self.install_command()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Python 3.11", result.stderr)
        self.assertFalse(self.bin.exists())
