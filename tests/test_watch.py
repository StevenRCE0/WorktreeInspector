import json
import os
import socket
import threading
import time
import unittest

from case import Case
from dummy import commit

from worktree_inspector import operations, server, state, watch

QUIET = 1.5


class Signals(Case):
    def setUp(self) -> None:
        super().setUp()
        self.running = server.bind(self.layout, 0)
        threading.Thread(target=self.running.serve_forever, daemon=True).start()
        self.addCleanup(self.running.server_close)
        self.addCleanup(self.running.shutdown)

    def connect(self, **headers: str) -> socket.socket:
        port = self.running.server_address[1]
        page = socket.create_connection(("127.0.0.1", port), timeout=10)
        self.addCleanup(page.close)
        sent = {
            "Host": f"127.0.0.1:{port}", "Upgrade": "websocket", "Connection": "Upgrade",
            "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==", **headers,
        }
        page.sendall(("GET /changes HTTP/1.1\r\n" + "".join(f"{key}: {value}\r\n" for key, value in sent.items()) + "\r\n").encode())
        self.reply = b""
        while not self.reply.endswith(b"\r\n\r\n"):
            self.reply += page.recv(1)
        return page

    def receive(self, page: socket.socket) -> str:
        kind, length = page.recv(1), page.recv(1)[0]
        self.assertEqual(kind, b"\x81")
        length = int.from_bytes(page.recv(2)) if length == 126 else length
        return page.recv(length).decode() if length else ""

    def quiet(self, page: socket.socket) -> bool:
        page.settimeout(QUIET)
        try:
            page.recv(100)
            return False
        except TimeoutError:
            return True
        finally:
            page.settimeout(10)

    def settle(self, page: socket.socket) -> None:
        while not self.quiet(page):
            pass

    def test_signals_what_the_page_shows_and_nothing_else(self) -> None:
        page = self.connect()
        self.assertIn(b"HTTP/1.1 101", self.reply)
        self.assertIn(b"Sec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=", self.reply)
        self.settle(page)

        tree = self.create("alpha")
        self.receive(page)
        self.settle(page)

        state.snapshot(self.layout)
        self.settle(page)
        state.snapshot(self.layout)
        self.assertTrue(self.quiet(page), "reading the state again must not signal a change")

        for change in [
            lambda: (self.main / "Library/File.swift").write_text("edited"),
            lambda: (tree / "Library/New.swift").write_text("new"),
            lambda: (tree / "Library/New.swift").unlink(),
            lambda: commit(tree / "Library", "theirs", File="x"),
        ]:
            change()
            self.assertEqual(self.receive(page), "")
            self.settle(page)

        with (tree / ".gitignore").open("a") as rules:
            rules.write("\nDerivedData/\n")
        self.settle(page)
        (tree / "DerivedData/Build").mkdir(parents=True)
        for index in range(200):
            (tree / f"DerivedData/Build/{index}.o").write_text("built")
        self.assertTrue(self.quiet(page), "build output must not signal a change")

    def test_tells_when_an_action_starts_and_ends_and_nothing_between(self) -> None:
        name = "long-" * 30 + "name"
        self.create(name)
        page = self.connect()
        self.settle(page)
        with self.paused("drop", lambda: operations.remove(self.layout, name)):
            self.assertEqual(json.loads(self.receive(page)), {"ongoing": {"action": "delete", "name": name}})
            (self.main / "Library/File.swift").write_text("edited")
            self.assertTrue(self.quiet(page))
            waiting = threading.Thread(target=lambda: self.create("next"))
            waiting.start()
        waiting.join()
        told = []
        while len(told) < 3:
            told += filter(None, [self.receive(page)])
        self.assertEqual([json.loads(text)["ongoing"] for text in told], [None, {"action": "create", "name": "next"}, None])

    def test_a_closed_page_is_forgotten(self) -> None:
        page = self.connect()
        self.assertEqual(len(self.running.listeners), 1)
        page.sendall(b"\x88\x80\0\0\0\0")
        self.assertEqual(page.recv(2), server.CLOSED)
        for _ in range(50):
            if not self.running.listeners:
                break
            time.sleep(0.1)
        self.assertFalse(self.running.listeners)

    def test_other_sites_and_plain_requests_are_refused(self) -> None:
        self.connect(Origin="http://example.com")
        self.assertIn(b" 403 ", self.reply)
        self.connect(Upgrade="none")
        self.assertIn(b" 426 ", self.reply)
        self.assertFalse(self.running.listeners)


class Matters(Case):
    def test_only_what_the_page_reads_from_git(self) -> None:
        inside = f"{self.main}/.git"
        for path, expected in {
            "HEAD": True, "index": True, "refs/heads/main": True, "modules/Library/HEAD": True, "preview.json": True,
            "ongoing.json": True, "ongoing.lock": False,
            "index.lock": False, "refs/heads/main.lock": False, "worktree.lock": False,
            "objects/ab/cdef": False, "deleted/x/tree/Build/repo/HEAD": False, "deleted/x/tree/App/.git": False,
            "modules/Library/objects/pack/tmp_pack": False,
        }.items():
            with self.subTest(path=path):
                self.assertEqual(watch.matters(self.layout, {f"{inside}/{path}"}), expected)

    def test_names_that_are_not_utf8(self) -> None:
        self.assertTrue(watch.matters(self.layout, {os.fsdecode(bytes(self.main / "Library") + b"/caf\xe9.swift")}))


if __name__ == "__main__":
    unittest.main()
