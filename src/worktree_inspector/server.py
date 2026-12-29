import base64
import hashlib
import json
import socket
import subprocess
import threading
from dataclasses import replace
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from socketserver import ThreadingTCPServer
from urllib.parse import parse_qs, urlsplit

from . import operations, preview, state, watch
from .git import GitError
from .operations import Busy, Layout, Refused
from .process import HOST, code

LARGEST_BODY = 10_000
WEBSOCKET = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
CLOSED = b"\x88\x00"
FIELDS = {"name": str, "snapshot": str, "squash": bool, "delete": bool, "message": str, "discard": bool, "aside": bool}
ICONS = {"/favicon.ico": "image/x-icon", "/favicon.svg": "image/svg+xml", "/apple-touch-icon.png": "image/png"}
POLICY = (
    "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; img-src 'self'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


def frame(text: str) -> bytes:
    data = text.encode()
    length = bytes([len(data)]) if len(data) < 126 else b"\x7e" + len(data).to_bytes(2)
    return b"\x81" + length + data


class Handler(BaseHTTPRequestHandler):
    def __init__(self, layout: Layout, started: int, *args) -> None:
        self.layout, self.started = layout, started
        super().__init__(*args)

    def own(self) -> bool:
        origin = self.headers.get("Origin")
        return origin is None or urlsplit(origin).netloc == self.headers.get("Host")

    def do_GET(self) -> None:
        if not self.own():
            return self.respond(403, "text/plain", "Requests from other sites are refused.")
        url = urlsplit(self.path)
        query = {key: values[0] for key, values in parse_qs(url.query, keep_blank_values=True).items()}
        try:
            match url.path:
                case "/":
                    self.respond(200, "text/html", files(__package__).joinpath("page.html").read_text())
                case icon if icon in ICONS:
                    self.respond(200, ICONS[icon], files(__package__).joinpath(icon[1:]).read_bytes())
                case "/about":
                    self.answer(200, {"root": str(self.layout.root), "base": self.layout.base, "code": self.started, "host": self.server.host})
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
        with self.server.listening:
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", base64.b64encode(hashlib.sha1((key + WEBSOCKET).encode()).digest()).decode())
            self.end_headers()
            self.server.listeners.add(self.connection)
        try:
            self.rfile.read(1)
            self.wfile.write(CLOSED)
        except OSError:
            pass
        finally:
            with self.server.listening:
                self.server.listeners.discard(self.connection)

    def do_POST(self) -> None:
        if not self.own() or self.headers.get_content_type() != "application/json":
            return self.answer(403, {"error": "Only JSON requests from the page itself are accepted."})
        try:
            body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), LARGEST_BODY)))
            if not isinstance(body, dict) or any(type(value) is not FIELDS.get(key) for key, value in body.items()):
                raise ValueError
            name = "" if self.path in {"/detach", "/update", "/stop"} else body["name"]
        except (ValueError, KeyError):
            return self.answer(400, {"error": f"Send JSON with a name, and only these fields: {', '.join(FIELDS)}."})
        try:
            match self.path:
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

    def answer(self, status: int, body: dict) -> None:
        self.respond(status, "application/json", json.dumps(body))

    def respond(self, status: int, kind: str, body: str | bytes) -> None:
        data = body if isinstance(body, bytes) else body.encode(errors="replace")
        try:
            self.send_response(status)
            self.send_header("Content-Type", kind if isinstance(body, bytes) else f"{kind}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Security-Policy", POLICY)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except ConnectionError:
            pass

    def log_message(self, *args) -> None:
        pass


class Door(ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class Server(ThreadingHTTPServer):
    def __init__(self, layout: Layout, port: int, host: str = HOST) -> None:
        super().__init__((HOST, port), partial(Handler, replace(layout, patient=False), code()))
        self.host, self.door = host, None
        if host != HOST:
            try:
                self.door = Door((host, self.server_address[1]), None)
            except OSError as error:
                super().server_close()
                raise Refused(f"cannot listen on {host}: {error.strerror}") from error
            self.door.finish_request = self.finish_request
            threading.Thread(target=self.door.serve_forever, daemon=True).start()
        self.layout, self.listeners, self.listening, self.ongoing = layout, set(), threading.Lock(), None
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

    def server_close(self) -> None:
        self.watch.stop()
        if self.door:
            self.door.shutdown()
            self.door.server_close()
        super().server_close()


def bind(layout: Layout, port: int, host: str = HOST) -> Server:
    return Server(layout, port, host)


def serve(layout: Layout, port: int, host: str = HOST) -> None:
    with bind(layout, port, host) as server:
        print(f"http://{HOST}:{server.server_address[1]}", flush=True)
        server.serve_forever()
