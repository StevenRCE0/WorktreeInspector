import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import ThreadingTCPServer
from urllib.parse import quote, urlsplit

from .operations import Refused

HOST = "127.0.0.1"
POLICY = (
    "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; img-src 'self'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


def address(port: int, name: str = "") -> str:
    return f"http://{HOST}:{port}/" + (f"{quote(name, safe='')}/" if name else "")


class Answering(BaseHTTPRequestHandler):
    def own(self) -> bool:
        origin = self.headers.get("Origin")
        return origin is None or urlsplit(origin).netloc == self.headers.get("Host")

    def answer(self, status: int, body: dict) -> None:
        self.respond(status, "application/json", json.dumps(body))

    def respond(self, status: int, kind: str, body: str | bytes, **headers: str) -> None:
        data = body if isinstance(body, bytes) else body.encode(errors="replace")
        try:
            self.send_response(status)
            self.send_header("Content-Type", kind if isinstance(body, bytes) else f"{kind}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Security-Policy", POLICY)
            self.send_header("Cache-Control", "no-store")
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(data)
        except ConnectionError:
            pass

    def log_message(self, *args) -> None:
        pass


class Door(ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class Listening(ThreadingHTTPServer):
    def __init__(self, handler, port: int, host: str = HOST) -> None:
        self.host, self.door = host, None
        super().__init__((HOST, port), handler)
        if host != HOST:
            try:
                self.door = Door((host, self.server_address[1]), None)
            except OSError as error:
                super().server_close()
                raise Refused(f"cannot listen on {host}: {error.strerror}") from error
            self.door.finish_request = self.finish_request
            threading.Thread(target=self.door.serve_forever, daemon=True).start()

    def server_close(self) -> None:
        if self.door:
            self.door.shutdown()
            self.door.server_close()
        super().server_close()
