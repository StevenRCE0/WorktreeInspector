import subprocess
import tempfile
import unittest
from pathlib import Path

import dummy
from dummy import git

from worktree_inspector import operations
from worktree_inspector.git import Repo
from worktree_inspector.operations import Layout


class Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.template = Path(folder.name).resolve() / "template"
        cls.template.mkdir()
        dummy.isolate(cls.template)
        dummy.build(cls.template)

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve() / "root"
        subprocess.run(["/bin/cp", "-Rc", str(self.template), str(self.root)], check=True)
        self.layout = Layout(self.root)
        self.main = self.root / "Main"

    def create(self, name: str) -> Path:
        return operations.create(self.layout, name)

    def merge(self, name: str, squash: bool = False) -> None:
        operations.merge(self.layout, name, squash)

    def remove(self, name: str, discard: bool = False) -> list[str]:
        return operations.remove(self.layout, name, discard)

    def head(self, repo: Path) -> str:
        return git(repo, "rev-parse", "HEAD")

    def assertRecorded(self, parent: Path, path: str) -> None:
        self.assertEqual(git(parent, "rev-parse", f"HEAD:{path}"), self.head(parent / path))

    def assertContains(self, repo: Path, commit: str) -> None:
        self.assertTrue(Repo(repo).contains(commit))
