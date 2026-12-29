import hashlib
import os
import unittest
from unittest import mock

import dummy
from case import Case
from dummy import CANVAS, REPOS, commit, git

from worktree_inspector import operations, preview, state
from worktree_inspector.operations import Refused


class Preview(Case):
    def setUp(self) -> None:
        super().setUp()
        self.sdk, self.app = self.main / "Library", self.main / "App"

    def mess(self) -> None:
        (self.sdk / "Other.swift").write_text("staged\n")
        git(self.sdk, "add", "Other.swift")
        (self.sdk / "Other.swift").write_text("staged\nthen more\n")
        (self.sdk / "Loose.swift").write_text("loose\n")
        (self.app / "Other.swift").unlink()
        (self.app / "Tool.sh").write_text("#!/bin/sh\n")
        (self.app / "Tool.sh").chmod(0o755)
        git(self.app, "add", "Tool.sh")
        (self.main / CANVAS / "Loose.swift").write_text("loose\n")
        (self.main / ".worktreeinclude").write_text("changed\n")

    def picture(self) -> dict:
        seen = {}
        for path in [".", *REPOS, CANVAS]:
            repo = self.main / path
            files = git(repo, "ls-files", "-co", "--exclude-standard").splitlines()
            seen[path] = (
                git(repo, "status", "--porcelain=v2", "--branch", "--ignore-submodules=all"),
                git(repo, "ls-files", "-s"),
                git(repo, "for-each-ref"),
                git(repo, "stash", "list"),
                {f: (hashlib.sha1((repo / f).read_bytes()).hexdigest(), os.access(repo / f, os.X_OK)) for f in files if (repo / f).is_file()},
            )
        return seen

    def agent(self, name: str = "alpha", snapshot: str | None = None):
        tree = operations.create(self.layout, name, snapshot)
        commit(tree / "Library", "sdk", File="agent")
        commit(tree / CANVAS, "canvas", File="agent")
        commit(tree / "App", "app", File="agent")
        (tree / "App/Draft.swift").write_text("draft\n")
        return tree

    def base(self, path: str) -> dict:
        return next(repo for repo in state.snapshot(self.layout)["base"]["repos"] if repo["path"] == path)


class Attach(Preview):
    def test_shows_the_layer_on_main_and_restores_it_exactly(self) -> None:
        self.mess()
        self.agent()
        before = self.picture()
        shown = preview.attach(self.layout, "alpha")
        self.assertEqual(set(shown), {"Library", "App", CANVAS})
        for path in shown:
            self.assertTrue((self.main / path / "File.swift").read_text().endswith("agent\n"))
            self.assertEqual(git(self.main / path, "branch", "--show-current"), "preview/alpha")
        self.assertEqual((self.sdk / "Other.swift").read_text(), "staged\nthen more\n")
        self.assertEqual((self.app / "Draft.swift").read_text(), "draft\n")
        self.assertFalse((self.app / "Other.swift").exists())
        self.assertEqual(self.layout.preview()["name"], "alpha")
        preview.detach(self.layout)
        self.assertEqual(self.picture(), before)
        self.assertIsNone(self.layout.preview())

    def test_works_on_top_of_a_snapshot_and_shallow_and_top_level_repos(self) -> None:
        self.mess()
        tree = self.agent(snapshot="Mine")
        commit(tree / "Library", "over mine", Other="agent")
        commit(tree / "Engine", "ffi", File="agent")
        commit(tree, "workspace", Note="agent")
        before = self.picture()
        self.assertEqual(len(preview.attach(self.layout, "alpha")), 5)
        self.assertEqual((self.sdk / "Other.swift").read_text(), "staged\nthen more\nagent\n")
        self.assertTrue((self.main / "Note.swift").exists())
        preview.detach(self.layout)
        self.assertEqual(self.picture(), before)

    @unittest.skipUnless(dummy.LFS, "git-lfs is not installed")
    def test_large_files_can_be_previewed(self) -> None:
        tree = self.create("alpha")
        (tree / "App/new.mp3").write_bytes(b"new" * 100)
        commit(tree / "App", "sound")
        preview.attach(self.layout, "alpha")
        self.assertEqual((self.app / "new.mp3").read_bytes(), b"new" * 100)
        preview.detach(self.layout)
        self.assertFalse((self.app / "new.mp3").exists())
        self.assertEqual((self.app / "send.mp3").read_bytes(), b"sound" * 100)


class Refuse(Preview):
    def test_the_same_lines_changed_twice_leave_main_alone(self) -> None:
        self.agent()
        (self.sdk / "File.swift").write_text("let one = 1\nlet two = 2\nlet three = 3\nmine\n")
        before = self.picture()
        with self.assertRaisesRegex(Refused, "same lines in File.swift"):
            preview.attach(self.layout, "alpha")
        self.assertEqual(self.picture(), before)
        self.assertIsNone(self.layout.preview())

    def test_a_failure_halfway_puts_everything_back(self) -> None:
        self.mess()
        self.agent()
        before, real, calls = self.picture(), preview.show, []

        def show(*args) -> None:
            calls.append(args)
            real(*args)
            if len(calls) == 2:
                raise KeyboardInterrupt

        with mock.patch.object(preview, "show", show), self.assertRaises(KeyboardInterrupt):
            preview.attach(self.layout, "alpha")
        self.assertEqual(self.picture(), before)
        self.assertIsNone(self.layout.preview())

    def test_other_operations_wait_until_it_is_detached(self) -> None:
        self.agent()
        self.create("beta")
        preview.attach(self.layout, "alpha")
        for attempt in [
            lambda: self.merge("beta"),
            lambda: self.remove("beta"),
            lambda: preview.attach(self.layout, "beta"),
        ]:
            with self.assertRaisesRegex(Refused, "preview of alpha"):
                attempt()
        preview.detach(self.layout)
        with self.assertRaisesRegex(Refused, "not showing a preview"):
            preview.detach(self.layout)
        with self.assertRaisesRegex(Refused, "nothing that Main lacks"):
            preview.attach(self.layout, "beta")


class Create(Preview):
    def about(self, name: str) -> dict:
        tree, seen = self.root / "Worktrees" / name, {}
        for path in [".", *REPOS, CANVAS]:
            repo = tree / path
            listed = git(repo, "for-each-ref", "--format=%(refname) %(symref) %(upstream) %(tree) %(parent) %(subject)", "refs/heads", "refs/remotes") if path != "." else ""
            files = git(repo, "ls-files", "-co", "--exclude-standard").splitlines()
            seen[path] = (
                git(repo, "log", "--format=%T %s"),
                git(repo, "status", "--porcelain", "--ignore-submodules=all"),
                sorted(listed.replace(name, "NAME").splitlines()),
                {file: (repo / file).read_bytes() for file in files if (repo / file).is_file()},
            )
        return seen

    def prepare(self, aside: bool) -> None:
        self.mess()
        (self.main / ".worktreeinclude").write_text("Engine/Engine.xcframework\nLibrary/Loose.swift\nLibrary/File.swift\nLibrary/New.swift\n")
        tree = self.agent()
        commit(tree / "Library", "new", New="agent")
        commit(tree, "workspace", Note="agent")
        if aside:
            (tree / ".worktreeinclude").write_text("Note.swift\n")
            commit(tree, "Include something else")

    def compare(self, aside: bool) -> None:
        self.prepare(aside)
        operations.create(self.layout, "plain")
        operations.create(self.layout, "carrying", "Mine")
        before = self.picture()
        preview.attach(self.layout, "alpha", aside=aside)
        self.assertIn("", self.layout.shown())
        (self.sdk / "File.swift").write_text("edited while testing\n")
        (self.main / CANVAS / "Fix.swift").write_text("fix\n")
        operations.create(self.layout, "later")
        operations.create(self.layout, "hauling", "Mine")
        self.assertEqual(self.about("later"), self.about("plain"))
        self.assertEqual(self.about("hauling"), self.about("carrying"))
        self.assertTrue((self.root / "Worktrees/later/Engine/Engine.xcframework/Engine").exists())
        during = {tree["name"]: tree for tree in state.snapshot(self.layout)["worktrees"]}
        preview.detach(self.layout, discard=True)
        after = {tree["name"]: tree for tree in state.snapshot(self.layout)["worktrees"]}
        self.assertEqual(during, after)
        for name in ["later", "hauling"]:
            self.remove(name, discard=True)
        self.assertEqual(self.picture(), before)

    def test_starts_from_main_without_the_preview(self) -> None:
        self.compare(aside=False)

    def test_starts_from_main_while_its_own_files_are_aside(self) -> None:
        self.compare(aside=True)

    def test_the_page_knows_what_is_beneath_the_preview(self) -> None:
        self.mess()
        self.agent()
        plain = {repo["path"]: (repo["uncommitted"], repo["recorded"]) for repo in state.snapshot(self.layout)["base"]["repos"]}
        preview.attach(self.layout, "alpha", aside=True)
        repos = state.snapshot(self.layout)["base"]["repos"]
        own = {repo["path"]: {**repo, **repo.get("beneath", {})} for repo in repos}
        self.assertEqual({path: (repo["uncommitted"], repo["recorded"]) for path, repo in own.items()}, plain)

    def test_merges_after_the_preview_has_ended(self) -> None:
        self.mess()
        self.agent()
        preview.attach(self.layout, "alpha")
        tree = operations.create(self.layout, "beta", "Mine")
        commit(tree / "Library", "beta", Third="beta")
        preview.detach(self.layout)
        self.layout.main.git("checkout", "--quiet", "--", ".worktreeinclude")
        (self.sdk / "Other.swift").write_text("staged\nthen more\n")
        git(self.sdk, "add", "Other.swift")
        operations.merge(self.layout, "beta", False, delete=True)
        self.assertEqual(git(self.sdk, "log", "-2", "--format=%s"), "beta\nMine")
        self.assertFalse((self.sdk / "File.swift").read_text().endswith("agent\n"))


class Aside(Preview):
    def test_clashing_work_is_set_aside_and_comes_back(self) -> None:
        self.mess()
        self.agent()
        (self.sdk / "File.swift").write_text("mine\n")
        (self.main / "Client/Loose.swift").write_text("loose\n")
        before = self.picture()
        with self.assertRaisesRegex(Refused, "aside"):
            preview.attach(self.layout, "alpha")
        preview.attach(self.layout, "alpha", aside=True)
        self.assertTrue((self.sdk / "File.swift").read_text().endswith("three = 3\nagent\n"))
        for path in [self.sdk / "Loose.swift", self.app / "Tool.sh", self.main / "Client/Loose.swift"]:
            self.assertFalse(path.exists())
        self.assertTrue((self.app / "Other.swift").exists())
        preview.detach(self.layout)
        self.assertEqual(self.picture(), before)

    def test_work_a_snapshot_brought_is_still_shown(self) -> None:
        (self.sdk / "Other.swift").write_text("mine\n")
        tree = operations.create(self.layout, "alpha", "Mine")
        commit(tree / "Library", "agent", Other="agent")
        (self.sdk / "Other.swift").write_text("something else\n")
        before = self.picture()
        preview.attach(self.layout, "alpha", aside=True)
        self.assertEqual((self.sdk / "Other.swift").read_text(), "mine\nagent\n")
        preview.detach(self.layout)
        self.assertEqual(self.picture(), before)


class Edits(Preview):
    def test_edits_made_while_testing_go_to_the_worktree(self) -> None:
        self.mess()
        tree = self.agent()
        before = self.picture()
        preview.attach(self.layout, "alpha")
        (self.sdk / "File.swift").write_text("let zero = 0\n" + (self.sdk / "File.swift").read_text())
        (self.main / CANVAS / "Fix.swift").write_text("fix\n")
        commit(self.main / CANVAS, "committed while testing")
        self.assertEqual([file["path"] for file in self.base("Library")["files"]], ["File.swift"])
        self.assertEqual([file["path"] for file in self.base(CANVAS)["files"]], ["Fix.swift"])
        with self.assertRaisesRegex(Refused, "edited during the preview"):
            preview.detach(self.layout)
        preview.detach(self.layout, "Fix while testing")
        self.assertEqual(self.picture(), before)
        self.assertTrue((tree / "Library/File.swift").read_text().startswith("let zero"))
        self.assertTrue((tree / CANVAS / "Fix.swift").exists())
        self.assertFalse((tree / "Library/Loose.swift").exists())
        for path in ["Library", CANVAS]:
            self.assertEqual(git(tree / path, "log", "-1", "--format=%s"), "Fix while testing")

    def test_edits_can_be_discarded(self) -> None:
        self.mess()
        tree = self.agent()
        before = self.picture()
        head = self.head(tree / "Library")
        preview.attach(self.layout, "alpha")
        (self.sdk / "File.swift").write_text("scratch\n")
        (self.sdk / "Scratch.swift").write_text("scratch\n")
        preview.detach(self.layout, discard=True)
        self.assertEqual(self.picture(), before)
        self.assertEqual(self.head(tree / "Library"), head)

    def test_edits_that_do_not_fit_stop_the_detach_and_stay(self) -> None:
        (self.sdk / "Loose.swift").write_text("loose\n")
        self.agent()
        preview.attach(self.layout, "alpha")
        (self.sdk / "Loose.swift").write_text("loose edit\n")
        with self.assertRaisesRegex(Refused, "do not fit alpha"):
            preview.detach(self.layout, "Fix")
        self.assertEqual((self.sdk / "Loose.swift").read_text(), "loose edit\n")
        self.assertEqual(self.layout.preview()["name"], "alpha")

    def test_a_switched_branch_stops_the_detach(self) -> None:
        self.agent()
        preview.attach(self.layout, "alpha")
        git(self.sdk, "switch", "-qc", "elsewhere")
        with self.assertRaisesRegex(Refused, "has left the branch"):
            preview.detach(self.layout)


class Update(Preview):
    def moved(self) -> list[str]:
        return state.snapshot(self.layout)["preview"]["moved"]

    def test_only_new_contents_count_as_a_change(self) -> None:
        tree = self.agent()
        preview.attach(self.layout, "alpha")
        self.assertEqual(self.moved(), [])
        git(tree / "App", "add", "--all")
        git(tree / "App", "commit", "-qm", "the same files, committed")
        self.assertEqual(self.moved(), [])
        (tree / "Library/Later.swift").write_text("later\n")
        self.assertEqual(self.moved(), ["Library"])
        (tree / "Library/Later.swift").unlink()
        self.assertEqual(self.moved(), [])
        commit(tree / "Client", "a repo that was not shown", File="agent")
        self.assertEqual(self.moved(), ["Client"])

    def test_updating_shows_the_new_work_and_still_restores_exactly(self) -> None:
        self.mess()
        tree = self.agent()
        before = self.picture()
        preview.attach(self.layout, "alpha", aside=True)
        commit(tree / "Library", "more", File="more")
        (self.sdk / "File.swift").write_text("let zero = 0\n" + (self.sdk / "File.swift").read_text())
        with self.assertRaisesRegex(Refused, "edited during the preview"):
            preview.update(self.layout)
        preview.update(self.layout, "Fix while testing")
        text = (self.sdk / "File.swift").read_text()
        self.assertTrue(text.startswith("let zero") and text.endswith("agent\nmore\n"), text)
        self.assertFalse((self.sdk / "Loose.swift").exists())
        self.assertEqual((self.moved(), self.base("Library")["files"]), ([], []))
        preview.detach(self.layout)
        self.assertEqual(self.picture(), before)

    def test_an_update_that_cannot_be_shown_leaves_main_restored(self) -> None:
        (self.sdk / "Other.swift").write_text("mine\n")
        tree = self.agent()
        before = self.picture()
        preview.attach(self.layout, "alpha")
        (tree / "Library/Other.swift").write_text("theirs\n")
        with self.assertRaisesRegex(Refused, "detached, but not attached again"):
            preview.update(self.layout)
        self.assertEqual(self.picture(), before)
        self.assertIsNone(self.layout.preview())


class Shown(Preview):
    def test_the_worktree_is_still_compared_with_the_real_main(self) -> None:
        self.mess()
        self.agent(snapshot="Mine")
        before = state.snapshot(self.layout)
        preview.attach(self.layout, "alpha")
        during = state.snapshot(self.layout)
        self.assertEqual(during["worktrees"], before["worktrees"])
        self.assertEqual((before["preview"], during["preview"]["name"]), (None, "alpha"))
        entry = self.base("Library")
        self.assertEqual((entry["message"], entry["files"]), ("Preview of alpha", []))
        self.assertIn("+agent", state.diff(self.layout, "alpha", "Library", "File.swift"))


if __name__ == "__main__":
    unittest.main()
