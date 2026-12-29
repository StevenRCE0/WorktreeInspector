import contextlib
import io
import threading
import unittest

import dummy
from case import Case
from dummy import CANVAS, REPOS, commit, git

from worktree_inspector.git import GitError, Repo
from worktree_inspector.operations import Refused


class Create(Case):
    def test_every_repo_is_on_the_branch_at_the_recorded_commit(self) -> None:
        tree = self.create("alpha")
        for path in [*REPOS, CANVAS]:
            with self.subTest(path):
                self.assertEqual(git(tree / path, "branch", "--show-current"), "alpha")
                self.assertEqual(self.head(tree / path), self.head(self.main / path))
        self.assertEqual(git(self.main, "status", "--porcelain"), "")
        states = {line[0] for line in dummy.lines(tree, "submodule", "status", "--recursive")}
        self.assertEqual(states, {" "})

    def test_workspace_and_ignored_framework_arrive(self) -> None:
        tree = self.create("alpha")
        self.assertTrue((tree / "Product.xcworkspace/contents.xcworkspacedata").exists())
        self.assertEqual((tree / "Engine/Engine.xcframework/Engine").read_text(), "binary")

    def test_uncommitted_work_stays_in_main(self) -> None:
        (self.main / "Library/Other.swift").write_text("mine")
        tree = self.create("alpha")
        self.assertNotEqual((tree / "Library/Other.swift").read_text(), "mine")

    def test_refuses_a_taken_name_and_an_escaping_name(self) -> None:
        self.create("alpha")
        for name in ["alpha", "../Main"]:
            with self.subTest(name), self.assertRaises(Refused):
                self.create(name)

    def test_a_failed_create_leaves_nothing(self) -> None:
        (self.main / CANVAS / ".git").rename(self.root / "elsewhere")
        with self.assertRaises((Refused, GitError)):
            self.create("alpha")
        self.assertFalse((self.root / "Worktrees/alpha").exists())
        self.assertFalse(Repo(self.main).exists("refs/heads/alpha"))

    def test_copies_run_the_hooks_of_main(self) -> None:
        hook = self.main / "Library/.git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\necho formatted > formatted\ngit add formatted\n")
        hook.chmod(0o755)
        tree = self.create("alpha")
        commit(tree / "Library", "change", File="x")
        self.assertIn("formatted", git(tree / "Library", "ls-files"))


class Merge(Case):
    def test_commits_and_pointers_land_at_every_level(self) -> None:
        tree = self.create("alpha")
        untouched = self.head(self.main / "Engine")
        made = {
            path: commit(tree / path, "change", File="x")
            for path in ["Library", CANVAS, "App", "Client"]
        }
        self.merge("alpha")
        for path, sha in made.items():
            with self.subTest(path):
                self.assertContains(self.main / path, sha)
        for path in REPOS:
            self.assertRecorded(self.main, path)
        self.assertRecorded(self.main / "App", "Bundles/Canvas")
        self.assertEqual(self.head(self.main / "Engine"), untouched)
        self.assertEqual(git(self.main / REPOS[0], "branch", "--show-current"), "stable")

    def test_a_shallow_repo_merges_back(self) -> None:
        self.assertTrue(Repo(self.main / "Engine").shallow())
        tree = self.create("alpha")
        sha = commit(tree / "Engine", "change", File="x")
        self.merge("alpha")
        self.assertContains(self.main / "Engine", sha)
        self.assertRecorded(self.main, "Engine")
        self.assertEqual(self.remove("alpha"), [])

    def test_two_agents_can_change_the_same_nested_repo(self) -> None:
        for name, file in [("alpha", "Alpha"), ("beta", "Beta")]:
            tree = self.create(name)
            commit(tree / CANVAS, name, **{file: "x"})
            commit(tree / "App", name, **{file: "x"})
        self.merge("alpha")
        self.merge("beta")
        for file in ["Alpha.swift", "Beta.swift"]:
            self.assertTrue((self.main / CANVAS / file).exists())
            self.assertTrue((self.main / "App" / file).exists())
        self.assertRecorded(self.main / "App", "Bundles/Canvas")
        self.assertRecorded(self.main, "App")


class Collide(Case):
    def test_my_uncommitted_edit_survives(self) -> None:
        tree = self.create("alpha")
        (self.main / "Library/Other.swift").write_text("mine")
        sha = commit(tree / "Library", "change", File="x")
        self.merge("alpha")
        self.assertContains(self.main / "Library", sha)
        self.assertEqual((self.main / "Library/Other.swift").read_text(), "mine")

    def test_a_colliding_uncommitted_edit_stops_the_merge(self) -> None:
        tree = self.create("alpha")
        (self.main / "Library/File.swift").write_text("mine")
        commit(tree / "Library", "change", File="x")
        with self.assertRaises(GitError):
            self.merge("alpha")
        self.assertEqual((self.main / "Library/File.swift").read_text(), "mine")

    def test_a_conflict_can_be_resolved_and_the_merge_run_again(self) -> None:
        tree = self.create("alpha")
        commit(tree / "Library", "theirs", File="theirs")
        app = commit(tree / "App", "app", File="x")
        commit(self.main / "Library", "ours", File="ours")
        with self.assertRaisesRegex(GitError, "CONFLICT"):
            self.merge("alpha")
        (self.main / "Library/File.swift").write_text("both")
        git(self.main / "Library", "commit", "--quiet", "-am", "resolve")
        self.merge("alpha")
        self.assertContains(self.main / "App", app)
        self.assertRecorded(self.main, "Library")

    def test_refuses_uncommitted_work_in_the_worktree(self) -> None:
        tree = self.create("alpha")
        (tree / CANVAS / "File.swift").write_text("scratch")
        with self.assertRaises(Refused):
            self.merge("alpha")

    def test_squash_lands_one_commit_and_removes_cleanly(self) -> None:
        tree = self.create("alpha")
        before = int(git(self.main / "Library", "rev-list", "--count", "HEAD"))
        commit(tree / "Library", "first", File="x")
        commit(tree / "Library", "second", File="y")
        self.merge("alpha", squash=True)
        self.assertEqual(int(git(self.main / "Library", "rev-list", "--count", "HEAD")), before + 1)
        self.assertRecorded(self.main, "Library")
        self.assertEqual(self.remove("alpha"), [])
        self.assertEqual(git(self.main / "Library", "for-each-ref", "refs/worktrees", "refs/heads/alpha"), "")

    @unittest.skipUnless(dummy.LFS, "git-lfs is not installed")
    def test_large_files_travel_both_ways(self) -> None:
        tree = self.create("alpha")
        self.assertEqual((tree / "App/send.mp3").read_bytes(), b"sound" * 100)
        (tree / "App/pause.mp3").write_bytes(b"quiet" * 100)
        commit(tree / "App", "Add a sound")
        self.merge("alpha")
        self.assertEqual((self.main / "App/pause.mp3").read_bytes(), b"quiet" * 100)


class Remove(Case):
    def test_after_a_merge_nothing_is_left(self) -> None:
        tree = self.create("alpha")
        commit(tree / "Library", "change", File="x")
        self.merge("alpha")
        self.assertEqual(self.remove("alpha"), [])
        self.assertFalse(tree.exists())
        for path in [".", *REPOS, CANVAS]:
            self.assertEqual(git(self.main / path, "for-each-ref", "refs/worktrees", "refs/heads/alpha"), "")

    def test_unmerged_commits_are_kept_in_main(self) -> None:
        tree = self.create("alpha")
        sha = commit(tree / CANVAS, "change", File="x")
        kept = self.remove("alpha")
        self.assertFalse(tree.exists())
        self.assertTrue(any("refs/worktrees/alpha/alpha" in line for line in kept))
        self.assertEqual(git(self.main / CANVAS, "rev-parse", "refs/worktrees/alpha/alpha"), sha)

    def test_refuses_uncommitted_and_stashed_work_unless_discarded(self) -> None:
        tree = self.create("alpha")
        (tree / "Library/File.swift").write_text("scratch")
        with self.assertRaises(Refused):
            self.remove("alpha")
        git(tree / "Library", "stash", "--quiet")
        with self.assertRaises(Refused):
            self.remove("alpha")
        self.remove("alpha", discard=True)
        self.assertFalse(tree.exists())

    def test_a_command_waits_for_the_one_before_it(self) -> None:
        self.create("alpha")
        made = threading.Thread(target=lambda: self.create("beta"))
        with contextlib.redirect_stderr(io.StringIO()) as said, self.paused("drop", lambda: self.remove("alpha")):
            made.start()
            made.join(1.5)
            self.assertTrue(made.is_alive())
            self.assertFalse((self.root / "Worktrees/beta").exists())
        made.join()
        self.assertIn("Main is busy: deleting alpha; waiting", said.getvalue())
        self.assertTrue((self.root / "Worktrees/beta/Library/File.swift").exists())
        self.assertIsNone(self.layout.ongoing())

    def test_a_record_left_by_a_killed_command_means_nothing(self) -> None:
        self.create("alpha")
        self.layout.working.write_text('{"action": "merge", "name": "gone"}')
        self.assertIsNone(self.layout.ongoing())
        self.assertEqual(self.remove("alpha"), [])
        self.assertFalse(self.layout.working.exists())

    def test_the_record_goes_when_an_action_fails(self) -> None:
        with self.assertRaises(Refused):
            self.remove("missing")
        self.assertFalse(self.layout.working.exists())

    def test_refuses_a_name_that_is_not_a_worktree(self) -> None:
        for name in ["missing", "../Main"]:
            with self.subTest(name), self.assertRaises(Refused):
                self.remove(name)


if __name__ == "__main__":
    unittest.main()
