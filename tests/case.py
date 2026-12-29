import os
import subprocess
import tempfile
import threading
import unittest
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import dummy
from dummy import git

from worktree_inspector import coordinator, operations, process, server
from worktree_inspector.git import Repo
from worktree_inspector.operations import Layout
from worktree_inspector.web import HOST, Listening, address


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

    def alone(self) -> None:
        home = self.root.parent
        for patch in [
            mock.patch.dict(os.environ, HOME=str(home)),
            mock.patch.object(coordinator, "SOCKET", home / "Library/Caches/worki.sock"),
            mock.patch.object(process, "LOGS", home / "logs"),
        ]:
            patch.start()
            self.addCleanup(patch.stop)

    def background(self, running: Listening) -> Listening:
        threading.Thread(target=running.serve_forever, daemon=True).start()
        self.addCleanup(running.server_close)
        self.addCleanup(running.shutdown)
        return running

    def serve(self, host: str = HOST) -> str:
        self.project = server.Project(self.layout)
        self.addCleanup(self.project.watch.stop)
        return address(self.background(server.Alone(self.project, 0, host)).server_address[1], self.layout.name)[:-1]

    def create(self, name: str) -> Path:
        return operations.create(self.layout, name)

    def merge(self, name: str, squash: bool = False) -> None:
        operations.merge(self.layout, name, squash)

    def remove(self, name: str, discard: bool = False) -> list[str]:
        return operations.remove(self.layout, name, discard)

    def head(self, repo: Path) -> str:
        return git(repo, "rev-parse", "HEAD")

    @contextmanager
    def paused(self, step: str, operation: Callable[[], object]) -> Iterator[None]:
        reached, resume, real = threading.Event(), threading.Event(), getattr(operations, step)

        def stop(*args):
            reached.set()
            resume.wait(60)
            return real(*args)

        with mock.patch.object(operations, step, stop):
            working = threading.Thread(target=operation)
            working.start()
            self.assertTrue(reached.wait(60))
            try:
                yield
            finally:
                resume.set()
                working.join()

    def assertRecorded(self, parent: Path, path: str) -> None:
        self.assertEqual(git(parent, "rev-parse", f"HEAD:{path}"), self.head(parent / path))

    def assertContains(self, repo: Path, commit: str) -> None:
        self.assertTrue(Repo(repo).contains(commit))
