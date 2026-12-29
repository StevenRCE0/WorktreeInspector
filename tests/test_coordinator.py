import json
import socket
import threading
import time
import unittest
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import replace
from unittest import mock

from case import Case

from worktree_inspector import coordinator, process, server
from worktree_inspector.operations import Layout, Refused
from worktree_inspector.web import address


class Shared(Case):
    def setUp(self) -> None:
        super().setUp()
        self.alone()
        self.other = replace(self.layout, called="other")
        self.running = []

    def coordinate(self) -> coordinator.Coordinator:
        shared = coordinator.Coordinator(0)
        threading.Thread(target=shared.serve_forever, daemon=True).start()
        self.port = shared.server_address[1]
        return shared

    def share(self) -> None:
        shared = self.coordinate()
        self.addCleanup(shared.server_close)
        self.addCleanup(shared.shutdown)
        self.addCleanup(self.end)

    def end(self) -> None:
        for name in self.names():
            self.ask(f"/{name}/stop", {})
        for running in self.running:
            running.join(10)
            self.assertFalse(running.is_alive())

    def attach(self, layout: Layout) -> threading.Thread:
        running = threading.Thread(target=server.run, args=[layout], daemon=True)
        with mock.patch("builtins.print"):
            running.start()
            self.until(lambda: layout.name in self.names())
        self.running.append(running)
        return running

    def until(self, true: Callable[[], bool]) -> None:
        for _ in range(100):
            if true():
                return
            time.sleep(0.05)
        self.fail("it did not happen in time")

    def names(self) -> list[str]:
        return [card["name"] for card in process.ask(self.port, "/projects")["projects"]]

    def ask(self, path: str, body: dict | None = None) -> tuple[int, str]:
        data = None if body is None else json.dumps(body).encode()
        try:
            with urllib.request.urlopen(urllib.request.Request(address(self.port)[:-1] + path, data, {"Content-Type": "application/json"})) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read().decode()

    def test_every_project_answers_on_one_port(self) -> None:
        self.share()
        self.assertEqual(self.ask("/")[0], 404)
        self.assertEqual(self.ask("/root/worktrees", {"name": "alpha"})[0], 404)
        first, second = self.attach(self.layout), self.attach(self.other)
        self.assertEqual(self.names(), ["root", "other"])
        self.assertEqual(json.loads(self.ask("/root/worktrees")[1])["root"], str(self.root))
        self.assertEqual(self.ask("/other/worktrees", {"name": "alpha"})[0], 201)
        for name in ["root", "other"]:
            self.ask(f"/{name}/")
            with urllib.request.urlopen(address(self.port)) as response:
                self.assertEqual(response.url, address(self.port, name))
        self.assertEqual(self.ask("/other/stop", {})[0], 200)
        second.join(10)
        self.assertFalse(second.is_alive())
        self.until(lambda: self.names() == ["root"])
        self.assertEqual((self.ask("/other/worktrees")[0], self.ask("/root/worktrees")[0]), (404, 200))
        self.ask("/root/stop", {})
        first.join(10)
        self.assertFalse(first.is_alive())

    def test_hands_over_many_connections_at_once_and_waits_for_slow_ones(self) -> None:
        self.share()
        self.attach(self.layout)
        self.attach(self.other)
        idle = socket.create_connection(("127.0.0.1", self.port))
        self.addCleanup(idle.close)
        found = []
        asking = [threading.Thread(target=lambda name=name: found.append(self.ask(f"/{name}/favicon.svg")[0])) for name in ["root", "other"] * 30]
        for thread in asking:
            thread.start()
        for thread in asking:
            thread.join(30)
        self.assertEqual(found, [200] * 60)
        idle.sendall(b"GET /root/fav")
        time.sleep(0.1)
        idle.sendall(b"icon.svg HTTP/1.1\r\nHost: x\r\n\r\n")
        self.assertTrue(idle.recv(100).startswith(b"HTTP/1.0 200"))

    def test_refuses_a_name_that_is_taken(self) -> None:
        self.share()
        self.attach(self.layout)
        with self.assertRaisesRegex(Refused, "root is already open for .*--name"):
            server.run(self.layout)
        with self.assertRaisesRegex(Refused, "worki serve"):
            process.open_page(self.other, "0.0.0.0")
        with self.assertRaisesRegex(Refused, "already running"):
            process.serve(0, "127.0.0.1")

    def test_a_project_takes_its_own_port_when_the_coordinator_ends(self) -> None:
        shared = self.coordinate()
        running = self.attach(self.layout)
        page = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        self.addCleanup(page.close)
        page.sendall(b"GET /root/changes HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nSec-WebSocket-Key: x\r\n\r\n")
        self.assertIn(b" 101 ", page.recv(1000))
        with mock.patch("builtins.print"):
            shared.shutdown()
            shared.server_close()
            self.until(lambda: process.running(self.layout) is not None)
        self.assertIn(process.running(self.layout)[0], process.PORTS)
        process.stop(self.layout)
        running.join(10)
        self.assertFalse(running.is_alive())

    def test_starting_the_coordinator_gathers_open_projects(self) -> None:
        coordinator.SOCKET.parent.mkdir(parents=True)
        with socket.socket(socket.AF_UNIX) as stale:
            stale.bind(str(coordinator.SOCKET))
        with mock.patch.object(process.webbrowser, "open"):
            process.open_page(self.layout)
        self.addCleanup(lambda: process.running(self.layout) and process.stop(self.layout))
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        started, real = [], coordinator.Coordinator
        with (
            mock.patch.object(process, "PORTS", [process.running(self.layout)[0]]),
            mock.patch.object(coordinator, "Coordinator", lambda *args: started.append(real(*args)) or started[0]),
            mock.patch("builtins.print"),
        ):
            serving = threading.Thread(target=process.serve, args=[self.port, "127.0.0.1"], daemon=True)
            serving.start()
            self.until(lambda: (process.running(self.layout) or [None])[0] == self.port)
            self.assertEqual(self.names(), ["root"])
            process.stop(self.layout)
            self.assertEqual(self.names(), [])
            started[0].shutdown()
            serving.join(10)
        self.assertFalse(coordinator.SOCKET.exists())

    def test_open_projects_come_back_when_the_coordinator_cannot_start(self) -> None:
        with mock.patch.object(process.webbrowser, "open"):
            process.open_page(self.layout)
        self.addCleanup(lambda: process.running(self.layout) and process.stop(self.layout))
        with socket.create_server(("127.0.0.1", 0)) as taken, mock.patch.object(process, "PORTS", [process.running(self.layout)[0]]):
            with self.assertRaisesRegex(Refused, "cannot use port"):
                process.serve(taken.getsockname()[1], "127.0.0.1")
        self.until(lambda: process.running(self.layout) is not None)


if __name__ == "__main__":
    unittest.main()
