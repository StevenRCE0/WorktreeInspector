import json
import re
import socket
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

from case import Case
from dummy import CANVAS, commit, git

from worktree_inspector import operations, server, state
from worktree_inspector.git import GitError
from worktree_inspector.operations import CREATING, Layout


class Entries(Case):
    def entry(self, worktree: str | None, path: str) -> dict:
        found = state.snapshot(self.layout)
        group = found["base"] if worktree is None else next(t for t in found["worktrees"] if t["name"] == worktree)
        return next(repo for repo in group["repos"] if repo["path"] == path)


class State(Entries):
    def test_groups_every_repo_by_worktree(self) -> None:
        self.create("alpha")
        self.create("feat/nested")
        found = state.snapshot(self.layout)
        self.assertEqual(found["base"]["name"], "Main")
        self.assertEqual([tree["name"] for tree in found["worktrees"]], ["alpha", "feat/nested"])
        for group in [found["base"], *found["worktrees"]]:
            self.assertEqual(len(group["repos"]), 6)
        self.assertFalse(any(repo["changed"] for tree in found["worktrees"] for repo in tree["repos"]))

    def test_is_empty_before_main_exists(self) -> None:
        self.assertIsNone(state.snapshot(Layout(self.root / "nowhere"))["base"])

    def test_the_base_can_have_any_name(self) -> None:
        self.main.rename(self.root / "Trunk")
        layout = Layout(self.root, "Trunk")
        operations.create(layout, "alpha")
        found = state.snapshot(layout)
        self.assertEqual((found["base"]["name"], found["worktrees"][0]["name"]), ("Trunk", "alpha"))

    def test_main_shows_uncommitted_files(self) -> None:
        repo = self.main / "Library"
        (repo / "Other.swift").write_text("struct Mine {}\n")
        (repo / "New file.swift").write_text("let new = 1\n")
        git(repo, "mv", "File.swift", "Moved.swift")
        entry = self.entry(None, "Library")
        found = {file["path"]: file for file in entry["files"]}
        self.assertEqual({path: file["state"] for path, file in found.items()},
                         {"Other.swift": "M", "New file.swift": "?", "Moved.swift": "R"})
        self.assertEqual((found["Moved.swift"]["from"], entry["uncommitted"]), ("File.swift", 3))
        self.assertIn("+struct Mine {}", state.diff(self.layout, None, "Library", "Other.swift"))
        self.assertIn("+let new = 1", state.diff(self.layout, None, "Library", "New file.swift"))
        self.assertIn("rename to Moved.swift", state.diff(self.layout, None, "Library", "Moved.swift"))

    def test_a_stopped_merge_shows_the_conflict(self) -> None:
        tree = self.create("alpha")
        commit(tree / "Library", "theirs", File="theirs")
        commit(self.main / "Library", "ours", File="ours")
        with self.assertRaises(GitError):
            self.merge("alpha")
        self.assertEqual([(file["path"], file["state"]) for file in self.entry(None, "Library")["files"]], [("File.swift", "U")])
        self.assertIn("+<<<<<<<", state.diff(self.layout, None, "Library", "File.swift"))

    def test_diff_only_answers_for_listed_changes(self) -> None:
        (self.root / "secret").write_text("secret")
        for repo, path in [("Library", "../../secret"), ("Library", "File.swift"), ("../..", "secret")]:
            with self.subTest(path):
                self.assertIsNone(state.diff(self.layout, None, repo, path))
        self.assertIsNone(state.diff(self.layout, "missing", "Library", "File.swift"))

    def test_a_worktree_being_created_is_listed_without_repos(self) -> None:
        seen = []
        with mock.patch.object(operations, "include", lambda *_: seen.append(state.snapshot(self.layout)["worktrees"])):
            self.create("alpha")
        self.assertEqual(seen, [[{"name": "alpha", "creating": True, "finished": False, "repos": []}]])
        self.assertNotIn(CREATING, git(self.main, "worktree", "list", "--porcelain"))


class Changes(Entries):
    def test_a_worktree_shows_everything_it_changed_and_nothing_main_did(self) -> None:
        for path in ["Library", "Engine", CANVAS]:
            with self.subTest(path):
                name = path.split("/")[-1].lower()
                tree = self.create(name)
                commit(tree / path, "Say why\n\nThe whole reason.", File="theirs")
                (tree / path / "Loose.swift").write_text("loose\n")
                commit(self.main / path, "mine", Other="mine")
                entry = self.entry(name, path)
                self.assertEqual([made["message"] for made in entry["commits"]], ["Say why\n\nThe whole reason."])
                self.assertEqual([(file["path"], file["uncommitted"]) for file in entry["files"]],
                                 [("File.swift", False), ("Loose.swift", True)])
                self.assertEqual((entry["behind"], entry["uncommitted"], entry["recorded"]), (1, 1, False))
                self.assertIn("+theirs", state.diff(self.layout, name, path, "File.swift"))
                self.assertIsNone(state.diff(self.layout, name, path, "Other.swift"))


class Landed(Entries):
    def test_merged_work_is_no_longer_a_change(self) -> None:
        for name, squash in [("alpha", False), ("beta", True)]:
            with self.subTest(name):
                tree = self.create(name)
                commit(tree / "Library", "first", **{name: "x"})
                commit(tree / CANVAS, "first", **{name: "x"})
                self.merge(name, squash)
                for path in ["Library", CANVAS, "App"]:
                    self.assertFalse(self.entry(name, path)["changed"], path)
                    self.assertEqual(self.entry(name, path)["files"], [], path)
                commit(tree / "Library", "second", **{f"{name}2": "x"})
                self.assertEqual([made["message"] for made in self.entry(name, "Library")["commits"]], ["second"])


class History(Entries):
    def test_one_history_marks_main_worktrees_and_references(self) -> None:
        repo = self.main / "Library"
        git(repo, "tag", "-a", "v1", "-m", "release")
        git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        started = self.head(repo)
        alpha, beta = self.create("alpha"), self.create("beta")
        mine = commit(repo, "mine", Other="mine")
        theirs = commit(alpha / "Library", "theirs\n\nWhy.", File="theirs")
        found = state.history(self.layout, "Library", 30)
        commits = {made["id"]: made for made in found["commits"]}
        marks = {id: {(mark["kind"], mark["name"]) for mark in made["marks"]} for id, made in commits.items()}
        self.assertEqual(marks[mine], {("base", "Main"), ("branch", "main")})
        self.assertEqual(marks[theirs], {("worktree", "alpha")})
        self.assertEqual(marks[started], {("worktree", "beta"), ("recorded", "recorded"), ("tag", "v1"), ("remote", "origin/main")})
        self.assertEqual((commits[theirs]["parents"], commits[theirs]["message"]), ([started], "theirs\n\nWhy."))
        self.assertFalse(found["more"])
        self.assertTrue(state.history(self.layout, "Library", 1)["more"])
        self.assertTrue(beta.exists())

    def test_shallow_nested_and_top_level_repos_have_one_too(self) -> None:
        tree = self.create("alpha")
        for path in ["Engine", CANVAS]:
            sha = commit(tree / path, "theirs", File="theirs")
            self.assertEqual(state.history(self.layout, path, 30)["commits"][0]["id"], sha)
        top = state.history(self.layout, "", 30)["commits"][0]["marks"]
        self.assertEqual([mark["name"] for mark in top], ["Main", "alpha", "main"])
        self.assertIsNone(state.history(self.layout, "../..", 30))


class Server(Case):
    def setUp(self) -> None:
        super().setUp()
        self.address = self.serve()

    def ask(self, path: str, body: object = None, **headers: str) -> tuple[int, str]:
        data = None if body is None else json.dumps(body).encode()
        kind = {} if body is None else {"Content-Type": "application/json"}
        request = urllib.request.Request(self.address + path, data, {**kind, **headers})
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read().decode()

    def test_reads_worktrees_and_diffs(self) -> None:
        tree = self.create("feat/one")
        commit(tree / "Library", "change", File="x")
        status, text = self.ask("/worktrees")
        self.assertEqual((status, json.loads(text)["worktrees"][0]["name"]), (200, "feat/one"))
        query = urllib.parse.urlencode({"worktree": "feat/one", "repo": "Library", "file": "File.swift"})
        self.assertIn("+x", self.ask(f"/diff?{query}")[1])
        self.assertIn("<title>", self.ask("/")[1])

    def test_the_page_only_calls_its_own_project(self) -> None:
        calls = re.findall(r"\b(?:fetch|send)\((.*)", self.ask("/")[1])
        self.assertEqual({path for call in calls for path in re.findall(r"[\"'`](/[^\"'`]*)", call)}, {"/projects"})

    def test_creates_and_merges(self) -> None:
        self.assertEqual(self.ask("/worktrees", {"name": "alpha"})[0], 201)
        tree = self.root / "Worktrees/alpha"
        before = int(git(self.main / "Library", "rev-list", "--count", "HEAD"))
        commit(tree / "Library", "one", File="x")
        commit(tree / "Library", "two", File="y")
        self.assertEqual(self.ask("/merge", {"name": "alpha", "squash": True})[0], 200)
        self.assertEqual(int(git(self.main / "Library", "rev-list", "--count", "HEAD")), before + 1)
        self.assertRecorded(self.main, "Library")

    def test_brings_a_snapshot_and_deletes_after_merging(self) -> None:
        (self.main / "Library/Other.swift").write_text("mine\n")
        self.assertEqual(self.ask("/worktrees", {"name": "alpha", "snapshot": "My work"})[0], 201)
        tree = self.root / "Worktrees/alpha"
        commit(tree / "Library", "theirs", File="x")
        status, text = self.ask("/delete", {"name": "alpha"})
        self.assertEqual((status, "commits that Main lacks" in text, tree.exists()), (409, True, True))
        self.assertEqual(self.ask("/merge", {"name": "alpha", "delete": True})[0], 200)
        self.assertFalse(tree.exists())
        self.assertEqual(git(self.main / "Library", "log", "-2", "--format=%s"), "theirs\nMy work")
        self.assertEqual(self.ask("/worktrees", {"name": "beta"})[0], 201)
        self.assertEqual(self.ask("/delete", {"name": "beta"})[0], 200)

    def test_attaches_and_detaches_a_preview(self) -> None:
        tree = self.create("alpha")
        commit(tree / "Library", "theirs", File="theirs")
        self.assertEqual(self.ask("/attach", {"name": "alpha"}), (200, '{"name": "alpha", "repos": ["Library"]}'))
        self.assertEqual(json.loads(self.ask("/worktrees")[1])["preview"], {"name": "alpha", "repos": ["Library"], "moved": []})
        self.assertEqual(self.ask("/merge", {"name": "alpha"})[0], 409)
        (self.main / "Library/Fix.swift").write_text("fix\n")
        self.assertEqual(self.ask("/detach", {})[0], 409)
        self.assertEqual(self.ask("/update", {})[0], 409)
        self.assertEqual(self.ask("/detach", {"message": "Fix"})[0], 200)
        self.assertTrue((tree / "Library/Fix.swift").exists())
        self.assertFalse((self.main / "Library/Fix.swift").exists())

    def test_drops_requests_while_something_is_running(self) -> None:
        self.create("alpha")
        self.create("beta")
        doing, answers = {"action": "delete", "name": "alpha"}, []
        with self.paused("drop", lambda: answers.append(self.ask("/delete", {"name": "alpha"}))):
            self.assertEqual(json.loads(self.ask("/worktrees")[1])["ongoing"], doing)
            for path, body in [("/worktrees", {"name": "new"}), ("/merge", {"name": "beta"}), ("/delete", {"name": "beta"}),
                               ("/delete", {"name": "alpha"}), ("/attach", {"name": "beta"}), ("/update", {}), ("/detach", {})]:
                with self.subTest(path=path, body=body):
                    status, text = self.ask(path, body)
                    self.assertEqual((status, json.loads(text)), (409, {"error": "Main is busy: deleting alpha", "ongoing": doing}))
        self.assertEqual(answers, [(200, '{"name": "alpha"}')])
        found = json.loads(self.ask("/worktrees")[1])
        self.assertEqual((found["ongoing"], [tree["name"] for tree in found["worktrees"]]), (None, ["beta"]))
        self.assertEqual(self.ask("/delete", {"name": "beta"})[0], 200)

    def test_explains_refusals(self) -> None:
        tree = self.create("alpha")
        (tree / "Library/File.swift").write_text("scratch")
        for path, name, reason in [
            ("/worktrees", "alpha", "already exists"),
            ("/worktrees", "../Main", "not a usable branch name"),
            ("/merge", "alpha", "uncommitted changes"),
            ("/merge", "missing", "is not a worktree"),
        ]:
            with self.subTest(path=path, name=name):
                status, text = self.ask(path, {"name": name})
                self.assertEqual(status, 409)
                self.assertIn(reason, json.loads(text)["error"])
        for body in [{}, [], {"name": 1}, {"name": "x", "squash": "yes"}, {"name": "x", "delete": 1}, {"name": "x", "snapshot": 1}]:
            with self.subTest(body=body):
                self.assertEqual(self.ask("/worktrees", body)[0], 400)

    def test_serves_the_icons_the_page_links(self) -> None:
        links = re.findall(r'<link rel="[a-z-]*icon" href="([^"]+)"', self.ask("/")[1])
        self.assertEqual({f"/{link}" for link in links}, set(server.ICONS))
        for path, kind in server.ICONS.items():
            with self.subTest(path=path), urllib.request.urlopen(self.address + path) as response:
                self.assertEqual(response.headers["Content-Type"], kind)
                self.assertEqual(response.read(), (Path(server.__file__).parent / path[1:]).read_bytes())

    def test_also_listens_on_another_address(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            try:
                probe.connect(("192.0.2.1", 9))
            except OSError:
                self.skipTest("this Mac has no network")
            own = probe.getsockname()[0]
        for host in [own, "0.0.0.0"]:
            port = urllib.parse.urlsplit(self.serve(host)).port
            for address in ["127.0.0.1", own]:
                with self.subTest(host=host, address=address):
                    self.address = f"http://{address}:{port}"
                    self.assertEqual(json.loads(self.ask("/projects")[1])["host"], host)
        with self.assertRaisesRegex(operations.Refused, "cannot listen on 192.0.2.1"):
            self.serve("192.0.2.1")

    def test_only_answers_under_its_own_name(self) -> None:
        origin, _, name = self.address.rpartition("/")
        for path in ["/", f"/{name}"]:
            with urllib.request.urlopen(origin + path) as response:
                self.assertEqual(response.url, f"{self.address}/")
        self.address = origin
        self.assertEqual([self.ask(path)[0] for path in ["/worktrees", "/other/worktrees"]], [404, 404])
        self.assertEqual(self.ask("/other/worktrees", {"name": "alpha"})[0], 404)
        self.assertEqual([card["name"] for card in json.loads(self.ask("/projects")[1])["projects"]], [name])

    def test_refuses_other_sites(self) -> None:
        self.assertEqual(self.ask("/worktrees", Host="page.example.ts.net")[0], 200)
        self.assertEqual(self.ask("/worktrees", {"name": "alpha"}, Origin="https://evil.example")[0], 403)
        self.assertEqual(self.ask("/worktrees", {"name": "alpha"}, **{"Content-Type": "text/plain"})[0], 403)
        self.assertEqual(self.ask("/worktrees", {"name": "alpha"}, Origin=self.address.rpartition("/")[0])[0], 201)
        proxied = {"Host": "page.example.ts.net", "Origin": "https://page.example.ts.net"}
        self.assertEqual(self.ask("/worktrees", {"name": "beta"}, **proxied)[0], 201)
        self.assertEqual(state.snapshot(self.layout)["worktrees"][0]["name"], "alpha")


if __name__ == "__main__":
    unittest.main()
