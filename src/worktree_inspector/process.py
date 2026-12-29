import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

from .operations import Layout, Refused

HOST = "127.0.0.1"
PORTS = range(5190, 5200)
LOG = Path.home() / "Library/Logs/WorktreeInspector.log"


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


def running(layout: Layout) -> tuple[int | None, dict, int | None]:
    free = None
    for port in PORTS:
        about = ask(port, "/about")
        if about is None:
            free = free or port
        elif (about.get("root"), about.get("base")) == (str(layout.root), layout.base):
            return port, about, free
    return None, {}, free


def open_page(layout: Layout, host: str | None = None) -> str:
    port, about, free = running(layout)
    host = host or about.get("host", HOST)
    if port and (about["code"], about.get("host", HOST)) != (code(), host):
        stop(layout)
        free, port = port, None
    if port is None:
        if free is None:
            raise Refused(f"ports {PORTS[0]} to {PORTS[-1]} are all in use")
        port = free
        start(layout, port, host)
    address = f"http://{HOST}:{port}"
    webbrowser.open(address)
    return address


def start(layout: Layout, port: int, host: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("w") as log:
        server = subprocess.Popen(
            [sys.executable, "-P", "-m", __package__, "--base", layout.base, "serve", str(layout.root), "--port", str(port), "--host", host],
            stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
        )
    for _ in range(100):
        if ask(port, "/about"):
            return
        if server.poll() is not None:
            break
        time.sleep(0.1)
    raise Refused(f"the page did not start: {LOG.read_text().strip() or 'no output'}")


def stop(layout: Layout) -> None:
    port, _, _ = running(layout)
    if port is None:
        raise Refused("the page is not running")
    ask(port, "/stop", {})
    for _ in range(100):
        if ask(port, "/about") is None:
            return
        time.sleep(0.1)
    raise Refused("the page did not stop")
