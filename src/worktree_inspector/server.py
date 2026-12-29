import base64
import hashlib
import json
import socket
import subprocess
import threading
from dataclasses import replace
from functools import partial
from http.server import ThreadingHTTPServer
from importlib.resources import files
from multiprocessing.reduction import recv_handle
from urllib.parse import parse_qs, unquote, urlsplit

from . import coordinator, operations, preview, state, watch
from .git import GitError
from .operations import Busy, Layout, Refused
from .process import PORTS, ask, code
from .web import HOST, Answering, Listening, address

LARGEST_BODY = 10_000
WEBSOCKET = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
CLOSED = b"\x88\x00"
FIELDS = {"name": str, "snapshot": str, "squash": bool, "delete": bool, "message": str, "discard": bool, "aside": bool}
ICONS = {"/favicon.ico": "image/x-icon", "/favicon.svg": "image/svg+xml", "/apple-touch-icon.png": "image/png"}


def frame(text: str) -> bytes:
    data = text.encode()
    length = bytes([len(data)]) if len(data) < 126 else b"\x7e" + len(data).to_bytes(2)
    return b"\x81" + length + data


class Handler(Answering):
    def __init__(self, project: "Project", *args) -> None:
        self.project, self.layout = project, project.layout
        super().__init__(*args)

    def inside(self) -> str | None:
        name, inside, rest = urlsplit(self.path).path.removeprefix("/").partition("/")
        return f"/{rest}" if inside and unquote(name) == self.layout.name else None

    def do_GET(self) -> None:
        if not self.own():
            return self.respond(403, "text/plain", "Requests from other sites are refused.")
        url, home = urlsplit(self.path), urlsplit(address(0, self.layout.name)).path
        if url.path in {"/", home[:-1]}:
            return self.respond(302, "text/plain", "", Location=home)
        if url.path == "/projects":
            return self.answer(200, {"host": self.server.host, "projects": [self.project.card]})
        query = {key: values[0] for key, values in parse_qs(url.query, keep_blank_values=True).items()}
        try:
            match self.inside():
                case "/":
                    self.respond(200, "text/html", files(__package__).joinpath("page.html").read_text())
                case icon if icon in ICONS:
                    self.respond(200, ICONS[icon], files(__package__).joinpath(icon[1:]).read_bytes())
                case "/worktrees":
                    self.answer(200, state.snapshot(self.layout))
                case "/changes":
                    self.listen()
                case "/diff":
                    text = state.diff(self.layout, query.get("worktree"), query.get("repo", ""), query.get("file", ""))
                    self.respond(404 if text is None else 200, "text/plain", text or "")
                case "/history":
                    limit = query.get("limit", "30")
                    found = state.history(self.layout, query.get("repo", ""), int(limit) if limit.isdecimal() else 30)
                    self.answer(200 if found else 404, found or {"error": "There is no such repository."})
                case _:
                    self.respond(404, "text/plain", "")
        except (GitError, OSError) as error:
            self.respond(500, "text/plain", str(error))

    def listen(self) -> None:
        key = self.headers.get("Sec-WebSocket-Key")
        if self.headers.get("Upgrade", "").lower() != "websocket" or not key:
            return self.respond(426, "text/plain", "This address only takes WebSockets.")
        self.protocol_version, self.close_connection = "HTTP/1.1", True
        with self.project.listening:
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", base64.b64encode(hashlib.sha1((key + WEBSOCKET).encode()).digest()).decode())
            self.end_headers()
            self.project.listeners.add(self.connection)
        try:
            self.rfile.read(1)
            self.wfile.write(CLOSED)
        except OSError:
            pass
        finally:
            with self.project.listening:
                self.project.listeners.discard(self.connection)

    def do_POST(self) -> None:
        if not self.own() or self.headers.get_content_type() != "application/json":
            return self.answer(403, {"error": "Only JSON requests from the page itself are accepted."})
        path = self.inside()
        try:
            body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), LARGEST_BODY)))
            if not isinstance(body, dict) or any(type(value) is not FIELDS.get(key) for key, value in body.items()):
                raise ValueError
            name = "" if path in {"/detach", "/update", "/stop"} else body["name"]
        except (ValueError, KeyError):
            return self.answer(400, {"error": f"Send JSON with a name, and only these fields: {', '.join(FIELDS)}."})
        try:
            match path:
                case "/worktrees":
                    self.answer(201, {"name": name, "path": str(operations.create(self.layout, name, body.get("snapshot")))})
                case "/merge":
                    operations.merge(self.layout, name, body.get("squash", False), body.get("delete", False))
                    self.answer(200, {"name": name})
                case "/delete":
                    operations.remove(self.layout, name, finished=True)
                    self.answer(200, {"name": name})
                case "/attach":
                    self.answer(200, {"name": name, "repos": preview.attach(self.layout, name, body.get("aside", False))})
                case "/update":
                    self.answer(200, {"repos": preview.update(self.layout, body.get("message"), body.get("discard", False))})
                case "/detach":
                    preview.detach(self.layout, body.get("message"), body.get("discard", False))
                    self.answer(200, {})
                case "/stop":
                    if (self.layout.main.path / ".git").is_dir():
                        with operations.alone(replace(self.layout, patient=True)):
                            pass
                    self.answer(200, {})
                    threading.Thread(target=self.server.shutdown).start()
                case _:
                    self.answer(404, {"error": "There is no such call."})
        except Busy as error:
            self.answer(409, {"error": str(error), "ongoing": error.ongoing})
        except (Refused, GitError) as error:
            self.answer(409, {"error": str(error)})
        except (OSError, subprocess.CalledProcessError) as error:
            self.answer(500, {"error": str(error)})


class Project:
    def __init__(self, layout: Layout) -> None:
        self.layout = replace(layout, patient=False)
        self.card = {"name": layout.name, "root": str(layout.root), "base": layout.base, "code": code()}
        self.listeners, self.listening, self.ongoing = set(), threading.Lock(), None
        self.watch = watch.Watch([layout.main.path, layout.worktrees], self.changed)

    def changed(self, paths: set[str]) -> None:
        before, self.ongoing = self.ongoing, self.layout.ongoing()
        if self.ongoing != before:
            if before and self.ongoing:
                self.send(json.dumps({"ongoing": None}))
            self.send(json.dumps({"ongoing": self.ongoing}))
        elif self.listeners and not self.ongoing and watch.matters(self.layout, paths):
            self.send("")

    def send(self, text: str) -> None:
        with self.listening:
            for listener in self.listeners:
                try:
                    listener.send(frame(text), socket.MSG_DONTWAIT)
                except OSError:
                    pass


class Alone(Listening):
    lost = False

    def __init__(self, project: Project, port: int, host: str = HOST) -> None:
        super().__init__(partial(Handler, project), port, host)


class Attached(ThreadingHTTPServer):
    lost = False

    def __init__(self, project: Project, link: socket.socket) -> None:
        super().__init__((HOST, 0), partial(Handler, project), bind_and_activate=False)
        self.socket.close()
        self.socket = link

    def get_request(self) -> tuple[socket.socket, tuple]:
        try:
            request = socket.socket(fileno=recv_handle(self.socket))
        except (EOFError, OSError, RuntimeError) as error:
            self.lost = True
            threading.Thread(target=self.shutdown).start()
            raise OSError("the coordinator has gone") from error
        return request, request.getpeername()


def opened(project: Project, host: str | None) -> tuple[Alone | Attached, int]:
    joined = coordinator.join(project.card)
    if joined:
        link, port = joined
        return Attached(project, link), port
    for port in PORTS:
        if ask(port, "/projects") is None:
            try:
                return Alone(project, port, host or HOST), port
            except OSError:
                pass
    raise Refused(f"ports {PORTS[0]} to {PORTS[-1]} are all in use")


def run(layout: Layout, host: str | None = None) -> None:
    project = Project(layout)
    try:
        while True:
            server, port = opened(project, host)
            with server:
                print(address(port, layout.name), flush=True)
                server.serve_forever()
            if not server.lost:
                return
    finally:
        project.watch.stop()
