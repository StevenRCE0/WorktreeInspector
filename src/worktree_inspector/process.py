import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote

from . import coordinator
from .operations import Layout, Refused
from .web import HOST, address

PORTS = range(5190, 5200)
LOGS = Path.home() / "Library/Logs/WorktreeInspector"


def code() -> int:
    return max(file.stat().st_mtime_ns for file in Path(__file__).parent.glob("*.py"))


def ask(port: int, path: str, body: dict | None = None) -> dict | None:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(f"http://{HOST}:{port}{path}", data, {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        error.close()
        return {}
    except urllib.error.URLError as error:
        if isinstance(error.reason, ConnectionRefusedError):
            return None
        return {}
    except (OSError, ValueError):
        return {}


def running(layout: Layout) -> tuple[int, dict] | None:
    for port in dict.fromkeys([coordinator.port() or PORTS[0], *PORTS]):
        listing = ask(port, "/projects") or {}
        for card in listing.get("projects", []):
            if (card["root"], card["base"]) == (str(layout.root), layout.base):
                return port, {**card, "host": listing["host"]}
    return None


def allowed(host: str | None) -> None:
    if host and coordinator.port():
        raise Refused("the coordinator decides who can reach the page; use --host with worki serve")


def open_page(layout: Layout, host: str | None = None) -> str:
    allowed(host)
    found, shared = running(layout), coordinator.port()
    if found:
        port, card = found
        layout = replace(layout, called=layout.called or card["name"])
        host = host or (None if shared else card["host"])
        if (card["code"], card["name"]) != (code(), layout.name) or shared not in {None, port} or host not in {None, card["host"]}:
            stop(layout)
            found = None
    port, _ = found or start(layout, host)
    webbrowser.open(address(port, layout.name))
    return address(port, layout.name)


def launch(layout: Layout, host: str | None = None) -> tuple[subprocess.Popen, Path]:
    LOGS.mkdir(parents=True, exist_ok=True)
    log = LOGS / f"{layout.name}.log"
    command = [sys.executable, "-P", "-m", __package__, "--base", layout.base, "run", str(layout.root), "--name", layout.name]
    with log.open("w") as output:
        return subprocess.Popen(
            [*command, *(["--host", host] if host else [])],
            stdin=subprocess.DEVNULL, stdout=output, stderr=output, start_new_session=True,
        ), log


def start(layout: Layout, host: str | None) -> tuple[int, dict]:
    project, log = launch(layout, host)
    for _ in range(100):
        found = running(layout)
        if found:
            return found
        if project.poll() is not None:
            break
        time.sleep(0.1)
    raise Refused(f"the page did not start: {log.read_text().strip() or 'no output'}")


def stop(layout: Layout) -> None:
    found = running(layout)
    if found is None:
        raise Refused("the page is not running")
    port, card = found
    ask(port, f"/{quote(card['name'], safe='')}/stop", {})
    for _ in range(100):
        if running(layout) is None:
            return
        time.sleep(0.1)
    raise Refused("the page did not stop")


def serve(port: int, host: str) -> None:
    if coordinator.port():
        raise Refused(f"a coordinator is already running at {address(coordinator.port())}")
    alone = []
    try:
        for listing in filter(None, [ask(place, "/projects") for place in PORTS]):
            for card in listing.get("projects", []):
                layout = Layout(Path(card["root"]), card["base"], called=card["name"])
                stop(layout)
                alone.append((layout, listing["host"]))
        shared = coordinator.Coordinator(port, host)
    except (OSError, Refused) as error:
        for layout, before in alone:
            launch(layout, before)
        raise error if isinstance(error, Refused) else Refused(f"cannot use port {port}: {error.strerror}") from error
    with shared:
        for layout, _ in alone:
            launch(layout)
        print(address(port), flush=True)
        shared.serve_forever()
