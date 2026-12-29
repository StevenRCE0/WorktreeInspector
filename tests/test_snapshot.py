import shutil
import unittest
from unittest import mock

import dummy
from case import Case
from dummy import CANVAS, commit, git

from worktree_inspector import operations, state
from worktree_inspector.git import GitError, Repo
from worktree_inspector.operations import Refused


class Snapshot(Case):
    def setUp(self) -> None:
        super().setUp()
        self.sdk = self.main / "Library"
        (self.sdk / "Other.swift").write_text("mine\n")
        (self.sdk / "New.swift").write_text("new\n")

    def snap(self, name: str = "alpha", message: str = "My work"):
        return operations.create(self.layout, name, message)

    def status(self, repo) -> str:
        return git(repo, "status", "--porcelain")

    def entry(self, path: str) -> dict:
        tree = state.snapshot(self.layout)["worktrees"][0]
        return next(repo for repo in tree["repos"] if repo["path"] == path)

    def subjects(self, repo) -> list[str]:
        return git(repo, "log", "--format=%s").splitlines()


class Bring(Snapshot):
    def test_uncommitted_files_arrive_as_one_named_commit_and_main_is_untouched(self) -> None:
        (self.sdk / "File.swift").unlink()
        git(self.sdk, "add", "New.swift")
        (self.main / CANVAS / "Loose.swift").write_text("loose\n")
        (self.main / ".worktreeinclude").write_text("changed\n")
        before = {path: (self.status(self.main / path), self.head(self.main / path)) for path in [".", "Library", CANVAS]}
        tree = self.snap()
        self.assertEqual({path: (self.status(self.main / path), self.head(self.main / path)) for path in before}, before)
        self.assertEqual((tree / "Library/Other.swift").read_text(), "mine\n")
        self.assertTrue((tree / "Library/New.swift").exists())
        self.assertFalse((tree / "Library/File.swift").exists())
        self.assertTrue((tree / CANVAS / "Loose.swift").exists())
        self.assertEqual((tree / ".worktreeinclude").read_text(), "changed\n")
        for path in [".", "Library", CANVAS]:
            self.assertEqual((self.subjects(tree / path)[0], Repo(tree / path).dirty()), ("My work", False))
        self.assertEqual(self.subjects(tree / "Engine"), self.subjects(self.main / "Engine"))

    def test_a_snapshot_alone_is_not_a_change_and_can_be_deleted(self) -> None:
        self.snap()
        found = state.snapshot(self.layout)["worktrees"][0]
        self.assertTrue(found["finished"])
        self.assertEqual((self.entry("Library")["files"], self.entry("Library")["snapshot"]), ([], "My work"))
        self.assertEqual(operations.remove(self.layout, "alpha", finished=True), [])
        self.assertEqual((self.sdk / "Other.swift").read_text(), "mine\n")
        self.assertEqual(git(self.sdk, "for-each-ref", "refs/snapshots", "refs/worktrees", "refs/heads/alpha"), "")

    def test_only_the_agents_own_changes_are_listed(self) -> None:
        tree = self.snap()
        commit(tree / "Library", "theirs", File="theirs")
        entry = self.entry("Library")
        self.assertEqual([made["message"] for made in entry["commits"]], ["theirs"])
        self.assertEqual([file["path"] for file in entry["files"]], ["File.swift"])

    def test_work_discarded_in_main_is_not_lost_with_the_worktree(self) -> None:
        self.snap()
        git(self.sdk, "checkout", "--", "Other.swift")
        self.assertFalse(state.snapshot(self.layout)["worktrees"][0]["finished"])
        with self.assertRaises(Refused):
            operations.remove(self.layout, "alpha", finished=True)
        kept = operations.remove(self.layout, "alpha")
        self.assertTrue(kept)
        self.assertEqual(git(self.sdk, "show", "refs/worktrees/alpha/alpha:Other.swift"), "mine")

    def test_refuses_conflicts_empty_messages_and_names_with_commits(self) -> None:
        with self.assertRaisesRegex(Refused, "commit message"):
            self.snap(message="  ")
        git(self.sdk, "branch", "taken")
        with self.assertRaisesRegex(Refused, "already has commits"):
            self.snap("taken")
        git(self.sdk, "stash", "-u")
        git(self.sdk, "switch", "-qc", "side")
        commit(self.sdk, "side", File="side")
        git(self.sdk, "switch", "-q", "main")
        commit(self.sdk, "main", File="main")
        Repo(self.sdk).run("merge", "side")
        with self.assertRaisesRegex(Refused, "unresolved conflicts"):
            self.snap()
        self.assertFalse((self.root / "Worktrees/alpha").exists())

    def test_a_failed_create_leaves_no_snapshot(self) -> None:
        (self.main / ".worktreeinclude").write_text("Library/.git\n")
        with self.assertRaises(Exception):
            self.snap()
        self.assertEqual(git(self.sdk, "for-each-ref", "refs/snapshots"), "")
        self.assertEqual((self.sdk / "Other.swift").read_text(), "mine\n")


class Return(Snapshot):
    def test_mains_edits_become_the_snapshot_commit_under_the_agents_work(self) -> None:
        tree = self.snap()
        commit(tree / "Library", "theirs", Other="theirs")
        self.merge("alpha")
        self.assertEqual(self.subjects(self.sdk)[:2], ["theirs", "My work"])
        self.assertEqual((self.sdk / "Other.swift").read_text(), "mine\ntheirs\n")
        self.assertEqual(self.status(self.sdk), "")
        self.assertRecorded(self.main, "Library")
        self.assertEqual(operations.remove(self.layout, "alpha", finished=True), [])

    def test_later_edits_in_main_stay_uncommitted(self) -> None:
        tree = self.snap()
        (self.sdk / "New.swift").write_text("new\nlater\n")
        (self.sdk / "Later.swift").write_text("later\n")
        commit(tree / "Library", "theirs", Other="theirs")
        self.merge("alpha")
        self.assertEqual((self.sdk / "New.swift").read_text(), "new\nlater\n")
        self.assertEqual(self.status(self.sdk).split(), ["M", "New.swift", "??", "Later.swift"])
        self.assertEqual((self.sdk / "Other.swift").read_text(), "mine\ntheirs\n")

    def test_a_later_edit_to_the_agents_file_stops_before_losing_it(self) -> None:
        tree = self.snap()
        (self.sdk / "Other.swift").write_text("mine\nlater\n")
        commit(tree / "Library", "theirs", Other="theirs")
        with self.assertRaises(GitError):
            self.merge("alpha")
        self.assertEqual((self.sdk / "Other.swift").read_text(), "mine\nlater\n")

    def test_files_discarded_in_main_come_back_with_the_merge(self) -> None:
        tree = self.snap()
        git(self.sdk, "checkout", "--", "Other.swift")
        commit(tree / "Library", "theirs", File="theirs")
        self.merge("alpha")
        self.assertEqual((self.sdk / "Other.swift").read_text(), "mine\n")
        self.assertEqual(self.status(self.sdk), "")

    def test_main_may_have_new_commits_meanwhile(self) -> None:
        tree = self.snap()
        commit_path = self.sdk / "Third.swift"
        commit_path.write_text("third\n")
        git(self.sdk, "add", "Third.swift")
        git(self.sdk, "commit", "-qm", "third", "--", "Third.swift")
        commit(tree / "Library", "theirs", Other="theirs")
        self.merge("alpha")
        self.assertEqual((self.sdk / "Other.swift").read_text(), "mine\ntheirs\n")
        self.assertTrue(commit_path.exists())
        self.assertEqual(self.status(self.sdk), "")

    def test_repos_the_agent_left_alone_stay_uncommitted(self) -> None:
        (self.main / "App/Other.swift").write_text("app\n")
        tree = self.snap()
        commit(tree / "Library", "theirs", File="theirs")
        self.merge("alpha")
        self.assertEqual(self.status(self.main / "App"), "M Other.swift")
        self.assertEqual(operations.remove(self.layout, "alpha", finished=True), [])

    def test_squash_keeps_the_snapshot_apart(self) -> None:
        tree = self.snap()
        commit(tree / "Library", "one", File="one")
        commit(tree / "Library", "two", File="two")
        self.merge("alpha", squash=True)
        self.assertEqual(self.subjects(self.sdk)[:2], ["alpha", "My work"])
        self.assertEqual(self.status(self.sdk), "")
        self.assertEqual(operations.remove(self.layout, "alpha", finished=True), [])

    def test_partly_staged_files_stop_the_merge_first(self) -> None:
        tree = self.snap()
        commit(tree / "Library", "theirs", File="theirs")
        git(self.sdk, "add", "Other.swift")
        (self.sdk / "Other.swift").write_text("mine\nmore\n")
        with self.assertRaisesRegex(Refused, "partly staged"):
            self.merge("alpha")
        self.assertEqual(git(self.sdk, "show", ":Other.swift"), "mine")

    @unittest.skipUnless(dummy.LFS, "git-lfs is not installed")
    def test_large_files_and_nested_repos_travel_too(self) -> None:
        app = self.main / "App"
        (app / "new.mp3").write_bytes(b"new" * 100)
        (self.main / CANVAS / "Loose.swift").write_text("loose\n")
        tree = self.snap()
        self.assertEqual((tree / "App/new.mp3").read_bytes(), b"new" * 100)
        commit(tree / "App", "theirs", File="x")
        commit(tree / CANVAS, "theirs", File="x")
        self.merge("alpha")
        self.assertEqual((app / "new.mp3").read_bytes(), b"new" * 100)
        self.assertEqual((self.status(app), self.status(self.main / CANVAS)), ("", ""))
        self.assertRecorded(app, "Bundles/Canvas")


class Delete(Case):
    def test_only_a_finished_worktree_is_deleted(self) -> None:
        tree = self.create("alpha")
        git(tree / "Library", "switch", "-qc", "aside")
        commit(tree / "Library", "aside", File="x")
        git(tree / "Library", "switch", "-q", "alpha")
        with self.assertRaisesRegex(Refused, "commits that Main lacks"):
            operations.remove(self.layout, "alpha", finished=True)
        self.assertTrue(tree.exists())
        git(tree / "Library", "branch", "-D", "aside")
        self.assertEqual(operations.remove(self.layout, "alpha", finished=True), [])


class Vanish(Case):
    def test_a_worktree_is_gone_before_its_files_are_deleted(self) -> None:
        tree, seen, delete = self.create("alpha"), [], shutil.rmtree

        def watched(path, **options) -> None:
            seen.append((tree.exists(), state.snapshot(self.layout)["worktrees"]))
            delete(path, **options)

        with mock.patch.object(operations.shutil, "rmtree", watched):
            operations.remove(self.layout, "alpha", finished=True)
        self.assertEqual(seen[-1], (False, []))
        self.assertFalse(self.layout.deleted.exists())

    def test_reading_while_a_worktree_disappears(self) -> None:
        self.create("alpha")
        self.create("beta")
        describe = state.describe

        def late(place):
            if place.worktree == "alpha" and (self.root / "Worktrees/alpha").exists():
                (self.root / "Worktrees/alpha").rename(self.root / "gone")
            return describe(place)

        with mock.patch.object(state, "describe", late):
            self.assertEqual([tree["name"] for tree in state.snapshot(self.layout)["worktrees"]], ["beta"])

    def test_a_damaged_worktree_is_still_reported(self) -> None:
        tree = self.create("alpha")
        (tree / ".git").write_text("nonsense")
        with self.assertRaises(GitError):
            state.snapshot(self.layout)

    def test_a_locked_worktree_stays_whole(self) -> None:
        tree = self.create("alpha")
        git(self.main, "worktree", "lock", str(tree))
        with self.assertRaisesRegex(GitError, "locked"):
            operations.remove(self.layout, "alpha", finished=True)
        self.assertEqual(git(tree, "status", "--porcelain"), "")
        self.assertTrue(state.snapshot(self.layout)["worktrees"][0]["finished"])
        git(self.main, "worktree", "unlock", str(tree))
        self.assertEqual(operations.remove(self.layout, "alpha", finished=True), [])

    def test_files_left_by_a_stopped_deletion_go_with_the_next(self) -> None:
        self.create("alpha")
        self.create("beta")
        with mock.patch.object(operations.shutil, "rmtree", lambda *_, **__: None):
            kept = operations.remove(self.layout, "alpha", finished=True)
        self.assertIn(str(self.layout.deleted), kept[0])
        self.assertEqual(operations.remove(self.layout, "beta", finished=True), [])
        self.assertFalse(self.layout.deleted.exists())


if __name__ == "__main__":
    unittest.main()
