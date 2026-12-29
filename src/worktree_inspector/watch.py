import subprocess
from collections import defaultdict
from collections.abc import Callable
from ctypes import CDLL, CFUNCTYPE, POINTER, c_char_p, c_double, c_int32, c_long, c_size_t, c_uint32, c_uint64, c_void_p
from pathlib import Path

from .operations import Layout

LATENCY = 0.3
SINCE_NOW = 0xFFFFFFFFFFFFFFFF
FILE_EVENTS = 0x10
UTF8 = 0x08000100
GIT_FILES = {"HEAD", "index", "packed-refs", "locked", "preview.json", "ongoing.json"}

ARRIVED = CFUNCTYPE(None, c_void_p, c_void_p, c_size_t, POINTER(c_char_p), POINTER(c_uint32), POINTER(c_uint64))
DRAINED = CFUNCTYPE(None, c_void_p)


def declare(library: CDLL, name: str, result: type | None, *arguments: type) -> Callable:
    function = getattr(library, name)
    function.restype, function.argtypes = result, arguments
    return function


system = CDLL(None)
core = CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
services = CDLL("/System/Library/Frameworks/CoreServices.framework/CoreServices")

queue_create = declare(system, "dispatch_queue_create", c_void_p, c_char_p, c_void_p)
queue_sync = declare(system, "dispatch_sync_f", None, c_void_p, c_void_p, DRAINED)
string_create = declare(core, "CFStringCreateWithCString", c_void_p, c_void_p, c_char_p, c_uint32)
array_create = declare(core, "CFArrayCreate", c_void_p, c_void_p, POINTER(c_void_p), c_long, c_void_p)
stream_create = declare(
    services, "FSEventStreamCreate", c_void_p, c_void_p, ARRIVED, c_void_p, c_void_p, c_uint64, c_double, c_uint32
)
stream_set_queue = declare(services, "FSEventStreamSetDispatchQueue", None, c_void_p, c_void_p)
stream_start = declare(services, "FSEventStreamStart", c_int32, c_void_p)
stream_stop = declare(services, "FSEventStreamStop", None, c_void_p)
stream_invalidate = declare(services, "FSEventStreamInvalidate", None, c_void_p)
stream_release = declare(services, "FSEventStreamRelease", None, c_void_p)


class Watch:
    def __init__(self, folders: list[Path], arrived: Callable[[set[str]], None]) -> None:
        self.arrived = ARRIVED(lambda _, __, count, paths, *___: arrived({_decode(paths[i]) for i in range(count)}))
        names = [string_create(None, str(folder).encode(), UTF8) for folder in folders]
        listed = array_create(None, (c_void_p * len(names))(*names), len(names), None)
        self.queue = queue_create(b"worktree-inspector.watch", None)
        self.stream = stream_create(None, self.arrived, None, listed, SINCE_NOW, LATENCY, FILE_EVENTS)
        stream_set_queue(self.stream, self.queue)
        if not stream_start(self.stream):
            raise OSError("macOS did not start watching the workspace for changes")

    def stop(self) -> None:
        stream_stop(self.stream)
        stream_invalidate(self.stream)
        queue_sync(self.queue, None, DRAINED(lambda _: None))
        stream_release(self.stream)


def _decode(path: bytes) -> str:
    return path.decode(errors="surrogateescape")


def matters(layout: Layout, paths: set[str]) -> bool:
    files = defaultdict(list)
    for path in paths:
        if path.startswith(f"{layout.deleted}/"):
            continue
        _, inside, rest = path.rpartition("/.git/")
        if inside:
            parts = rest.split("/")
            if not rest.endswith(".lock") and (parts[-1] in GIT_FILES or "refs" in parts):
                return True
        else:
            files[Path(path).parent].append(path)
    repos = defaultdict(list)
    for folder, found in files.items():
        repo = next((place for place in [folder, *folder.parents] if (place / ".git").exists()), None)
        if repo is None or not repo.is_relative_to(layout.root):
            return True
        repos[repo] += found
    return any(not ignored(repo, found) for repo, found in repos.items())


def ignored(repo: Path, paths: list[str]) -> bool:
    listed = "\0".join(paths).encode(errors="surrogateescape")
    found = subprocess.run(["git", "-C", str(repo), "check-ignore", "-z", "--stdin"], input=listed, capture_output=True)
    return found.stdout.count(b"\0") == len(paths)
