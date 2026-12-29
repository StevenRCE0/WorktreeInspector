import json
import os
import socket
import threading
import time
from multiprocessing.reduction import send_handle
from pathlib import Path
from socketserver import StreamRequestHandler, ThreadingUnixStreamServer
from typing import NamedTuple
from urllib.parse import unquote, urlsplit

from .operations import Refused
from .web import HOST, Answering, Listening

SOCKET = Path.home() / "Library/Caches/worki.sock"


def connect() -> socket.socket:
    link = socket.socket(socket.AF_UNIX)
    link.settimeout(10)
    try:
        link.connect(str(SOCKET))
    except OSError:
        link.close()
        raise
    return link


def write(link: socket.socket, message: dict) -> None:
    link.sendall(json.dumps(message).encode() + b"\n")


def read(link: socket.socket) -> dict:
    # Unbuffered, because reading past the line would swallow a connection handed over right after it.
    with link.makefile("rb", buffering=0) as lines:
        return json.loads(lines.readline())


def port() -> int | None:
    try:
        with connect() as link:
            return read(link)["port"]
    except (OSError, ValueError):
        return None


def join(card: dict) -> tuple[socket.socket, int] | None:
    try:
        link = connect()
    except OSError:
        return None
    try:
        port = read(link)["port"]
        write(link, card)
        error = read(link)["error"]
    except (OSError, ValueError):
        link.close()
        return None
    if error:
        link.close()
        raise Refused(error)
    link.settimeout(None)
    return link, port


class Place(NamedTuple):
    card: dict
    link: socket.socket
    turn: threading.Lock


class Listing(Answering):
    def do_GET(self) -> None:
        if not self.own():
            self.respond(403, "text/plain", "Requests from other sites are refused.")
        elif urlsplit(self.path).path == "/projects":
            self.answer(200, {"host": self.server.host, "projects": self.server.cards()})
        else:
            self.respond(404, "text/plain", "No project is open. Run worki open in one.")

    def do_POST(self) -> None:
        self.answer(404, {"error": "No project is open."})


class Welcome(StreamRequestHandler):
    def handle(self) -> None:
        self.server.welcome(self.request)


class Joining(ThreadingUnixStreamServer):
    daemon_threads = True


class Coordinator(Listening):
    def __init__(self, port: int, host: str = HOST) -> None:
        self.places, self.latest, self.changing, self.joining = {}, None, threading.Lock(), None
        super().__init__(Listing, port, host)
        SOCKET.parent.mkdir(parents=True, exist_ok=True)
        SOCKET.unlink(missing_ok=True)
        self.joining = Joining(str(SOCKET), Welcome)
        self.joining.welcome = self.welcome
        threading.Thread(target=self.joining.serve_forever, daemon=True).start()

    def cards(self) -> list[dict]:
        with self.changing:
            return [place.card for place in self.places.values()]

    def welcome(self, link: socket.socket) -> None:
        try:
            write(link, {"port": self.server_address[1]})
            card = read(link)
        except (OSError, ValueError):
            return
        place = Place(card, link, threading.Lock())
        with place.turn:
            with self.changing:
                other = self.places.get(card["name"])
                if other is None:
                    self.places[card["name"]] = place
            try:
                write(link, {"error": other and f"{card['name']} is already open for {other.card['root']}; choose another name with --name"})
                if other:
                    return
            except OSError:
                pass
        try:
            while link.recv(1, socket.MSG_PEEK):
                with place.turn:
                    pass
        except OSError:
            pass
        with self.changing:
            del self.places[card["name"]]

    def place(self, request: socket.socket) -> Place | None:
        start = b""
        for _ in range(500):
            start = request.recv(2048, socket.MSG_PEEK)
            if not start or b"\n" in start or len(start) == 2048:
                break
            time.sleep(0.01)
        words = start.split(b"\n")[0].split()
        path = urlsplit(words[1].decode("latin-1")).path if len(words) > 1 else "/projects"
        if path == "/projects":
            return None
        name, inside, rest = path.removeprefix("/").partition("/")
        name = unquote(name)
        with self.changing:
            if name in self.places:
                if inside and not rest:
                    self.latest = name
                return self.places[name]
            return self.places.get(self.latest) or next(reversed(self.places.values()), None)

    def finish_request(self, request: socket.socket, address: tuple) -> None:
        place = self.place(request)
        if place:
            try:
                with place.turn:
                    send_handle(place.link, request.fileno(), None)
                # Closed without a shutdown, which would end the connection for the project too.
                return os.close(request.detach())
            except (OSError, RuntimeError):
                pass
        super().finish_request(request, address)

    def server_close(self) -> None:
        if self.joining:
            self.joining.shutdown()
            self.joining.server_close()
            SOCKET.unlink(missing_ok=True)
        with self.changing:
            for place in self.places.values():
                place.link.shutdown(socket.SHUT_RDWR)
        super().server_close()
