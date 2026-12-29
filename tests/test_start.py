import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from case import Case

from worktree_inspector import cli, process
from worktree_inspector.operations import Layout, Refused

HOME = Path(__file__).resolve().parents[1]


class Workspace(Case):
    def run_cli(self, *arguments: str) -> None:
        with mock.patch("sys.argv", ["worki", *arguments]):
            cli.main()

    def test_every_command_uses_the_workspace_around_the_current_or_named_folder(self) -> None:
        self.addCleanup(os.chdir, Path.cwd())
        with mock.patch.object(process, "open_page", lambda layout, host: layout.root), mock.patch("builtins.print") as printed:
            os.chdir(self.root)
            self.run_cli()
            self.run_cli("create", "alpha")
            for inside in [self.main / "Library", self.root / "Worktrees/alpha/App"]:
                os.chdir(inside)
                self.run_cli()
            os.chdir("/")
            self.run_cli("open", str(self.root))
            self.run_cli("create", "beta", "--in", str(self.root))
        shown = [call.args[0] for call in printed.call_args_list]
        self.assertEqual(shown, [self.root, self.root / "Worktrees/alpha", self.root, self.root, self.root, self.root / "Worktrees/beta"])

    def test_anywhere_else_is_refused(self) -> None:
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir("/")
        for command in [[], ["run"], ["create", "alpha"], ["stop", "/tmp"]]:
            with self.subTest(command=command), self.assertRaisesRegex(SystemExit, "there is no Main repository"):
                self.run_cli(*command)


class Page(Case):
    def setUp(self) -> None:
        super().setUp()
        self.alone()

    def test_starts_once_opens_restarts_for_new_code_and_stops(self) -> None:
        opened = []
        with mock.patch.object(process.webbrowser, "open", opened.append):
            address = process.open_page(self.layout)
            self.addCleanup(self.end)
            self.assertEqual(process.open_page(self.layout), address)
            self.assertEqual(opened, [address, address])
            process.open_page(self.layout, "0.0.0.0")
            process.open_page(self.layout)
            self.assertEqual(process.running(self.layout)[1]["host"], "0.0.0.0")
            self.assertTrue(process.open_page(replace(self.layout, called="other name")).endswith("/other%20name/"))
            self.assertTrue(process.open_page(self.layout).endswith("/other%20name/"))
            self.assertIsNone(process.running(Layout(self.root / "elsewhere")))
            with mock.patch.object(process, "code", lambda: 1), mock.patch.object(process, "start", return_value=(1, {})) as start:
                process.open_page(self.layout)
                start.assert_called_once()
            self.assertIsNone(process.running(self.layout))
            with self.assertRaisesRegex(Refused, "not running"):
                process.stop(self.layout)

    def end(self) -> None:
        if process.running(self.layout):
            process.stop(self.layout)


class Install(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        (self.home / ".claude").mkdir()

    def install(self, path: str = "/usr/bin:/bin") -> subprocess.CompletedProcess[str]:
        environment = {"HOME": str(self.home), "PATH": path, "SHELL": "/bin/zsh"}
        return subprocess.run([HOME / "install"], env=environment, capture_output=True, text=True)

    def test_links_the_command_and_the_skill_and_can_run_again(self) -> None:
        self.assertEqual(self.install().returncode, 0)
        command = self.home / ".local/bin/worki"
        again = self.install(f"{command.parent}:/usr/bin:/bin")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual((self.home / ".zprofile").read_text().count(".local/bin"), 1)
        self.assertTrue((self.home / ".claude/skills/worki/SKILL.md").is_file())
        self.assertFalse((self.home / ".config").exists())
        shown = subprocess.run([command, "--help"], cwd="/", env={"HOME": str(self.home), "PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
        self.assertIn("opens the page", shown.stdout)

    def test_leaves_someone_elses_command_alone(self) -> None:
        command = self.home / ".local/bin/worki"
        command.parent.mkdir(parents=True)
        command.write_text("theirs")
        refused = self.install()
        self.assertEqual((refused.returncode, command.read_text()), (1, "theirs"))
        self.assertIn("already exists", refused.stderr)


if __name__ == "__main__":
    unittest.main()
