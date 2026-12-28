import json
import subprocess
import threading
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from urllib.parse import parse_qs, urlsplit

from . import operations, preview, state
from .git import GitError
from .operations import Layout, Refused
from .process import code

HOST = "127.0.0.1"
LARGEST_BODY = 10_000
FIELDS = {"name": str, "snapshot": str, "squash": bool, "delete": bool, "message": str, "discard": bool, "aside": bool}
POLICY = (
    "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


class Handler(BaseHTTPRequestHandler):
    def __init__(self, layout: Layout, started: int, *args) -> None:
        self.layout, self.started = layout, started
        super().__init__(*args)

    def local(self) -> bool:
        port = self.server.server_address[1]
        hosts = {f"{HOST}:{port}", f"localhost:{port}"}
        origin = self.headers.get("Origin")
        return self.headers.get("Host") in hosts and (origin is None or origin.removeprefix("http://") in hosts)

    def do_GET(self) -> None:
        if not self.local():
            return self.respond(403, "text/plain", "This page is only served to this Mac.")
        url = urlsplit(self.path)
        query = {key: values[0] for key, values in parse_qs(url.query, keep_blank_values=True).items()}
        try:
            match url.path:
                case "/":
                    self.respond(200, "text/html", files(__package__).joinpath("page.html").read_text())
                case "/about":
                    self.answer(200, {"root": str(self.layout.root), "base": self.layout.base, "code": self.started})
                case "/worktrees":
                    self.answer(200, state.snapshot(self.layout))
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

    def do_POST(self) -> None:
        if not self.local() or self.headers.get_content_type() != "application/json":
            return self.answer(403, {"error": "Only JSON requests from this Mac are accepted."})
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
                    operations.merge(self.layout, name, body.get("squash", False))
                    if body.get("delete", False):
                        try:
                            operations.remove(self.layout, name, finished=True)
                        except (Refused, GitError) as error:
                            return self.answer(409, {"error": f"Merged, but not deleted: {error}"})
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
                        operations.wait(self.layout)
                    self.answer(200, {})
                    threading.Thread(target=self.server.shutdown).start()
                case _:
                    self.answer(404, {"error": "There is no such call."})
        except (Refused, GitError) as error:
            self.answer(409, {"error": str(error)})
        except (OSError, subprocess.CalledProcessError) as error:
            self.answer(500, {"error": str(error)})

    def answer(self, status: int, body: dict) -> None:
        self.respond(status, "application/json", json.dumps(body))

    def respond(self, status: int, kind: str, body: str) -> None:
        data = body.encode(errors="replace")
        try:
            self.send_response(status)
            self.send_header("Content-Type", f"{kind}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Security-Policy", POLICY)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except ConnectionError:
            pass

    def log_message(self, *args) -> None:
        pass


def bind(layout: Layout, port: int) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((HOST, port), partial(Handler, layout, code()))


def serve(layout: Layout, port: int) -> None:
    with bind(layout, port) as server:
        print(f"http://{HOST}:{server.server_address[1]}", flush=True)
        server.serve_forever()
