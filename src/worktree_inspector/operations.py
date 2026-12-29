import fcntl
import functools
import inspect
import json
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import IO

from .git import GitError, Repo


CREATING = "being created"
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
CONFLICTS = {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}
DOING = {
    "create": "creating", "merge": "merging", "delete": "deleting",
    "attach": "attaching", "update": "updating the preview of", "detach": "detaching",
}


class Refused(Exception):
    pass


class Busy(Refused):
    def __init__(self, layout: "Layout") -> None:
        self.ongoing = layout.ongoing()
        doing = f": {DOING[self.ongoing['action']]} {self.ongoing['name']}" if self.ongoing else ""
        super().__init__(f"{layout.base} is busy{doing}")


@contextmanager
def alone(layout: "Layout") -> Iterator[None]:
    if not (layout.main.path / ".git").is_dir():
        raise Refused(f"there is no {layout.base} repository in {layout.root}")
    with layout.lock.open("w") as lock:
        if not acquired(lock):
            busy = Busy(layout)
            if not layout.patient:
                raise busy
            print(f"{busy}; waiting", file=sys.stderr)
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def acquired(lock: IO) -> bool:
    for attempt in range(5):
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            time.sleep(0.05)
    return False


def recorded[**P, R](action: str) -> Callable[[Callable[P, R]], Callable[P, R]]:
    def decorate(operation: Callable[P, R]) -> Callable[P, R]:
        @functools.wraps(operation)
        def run(*args: P.args, **kwargs: P.kwargs) -> R:
            given = inspect.signature(operation).bind(*args, **kwargs).arguments
            layout = given["layout"]
            with alone(layout):
                name = given["name"] if "name" in given else (layout.preview() or {}).get("name")
                if name is None:
                    return operation(*args, **kwargs)
                fresh = layout.working.with_suffix(".lock")
                fresh.write_text(json.dumps({"action": action, "name": name}) + "\n")
                fresh.replace(layout.working)
                try:
                    return operation(*args, **kwargs)
                finally:
                    layout.working.unlink()

        return run

    return decorate


def descend(tree: Repo, source: Repo) -> Iterator[tuple[Repo, Repo]]:
    for module in tree.submodules():
        pair = tree.child(module.path), source.child(module.path)
        yield from descend(*pair)
        yield pair


def branch(name: str) -> str:
    return f"preview/{name}"


@dataclass(frozen=True)
class Source:
    path: str
    repo: Repo
    head: str
    recorded: str | None
    shown: dict | None

    def dirty(self) -> bool:
        return self.shown["before"] != self.head if self.shown else self.repo.dirty()


def beneath(main: Repo, shown: dict[str, dict], path: str = "", recorded: str | None = None) -> Iterator[Source]:
    repo, entry = main.child(path), shown.get(path)
    if not (repo.path / ".git").exists():
        return
    head = entry["head"] if entry else repo.head()
    yield Source(path, repo, head, recorded, entry)
    for module in repo.submodules(entry["before"] if entry else None):
        link = repo.run("rev-parse", "--verify", "--quiet", f"{head}:{module.path}").stdout.strip()
        yield from beneath(main, shown, f"{path}/{module.path}".lstrip("/"), link)


@dataclass(frozen=True)
class Layout:
    root: Path
    base: str = "Main"
    patient: bool = True
    called: str | None = None

    @property
    def name(self) -> str:
        return self.called or self.root.name

    @property
    def main(self) -> Repo:
        return Repo(self.root / self.base)

    @property
    def worktrees(self) -> Path:
        return self.root / "Worktrees"

    @property
    def record(self) -> Path:
        return self.main.path / ".git/preview.json"

    @property
    def deleted(self) -> Path:
        return self.main.path / ".git/deleted"

    @property
    def working(self) -> Path:
        return self.main.path / ".git/ongoing.json"

    @property
    def lock(self) -> Path:
        return self.main.path / ".git/worktree.lock"

    def ongoing(self) -> dict | None:
        try:
            ongoing = json.loads(self.working.read_text())
            with self.lock.open() as lock:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return ongoing
        except FileNotFoundError:
            pass
        return None

    def preview(self) -> dict | None:
        return json.loads(self.record.read_text()) if self.record.is_file() else None

    def shown(self) -> dict[str, dict]:
        preview = self.preview() or {"name": "", "repos": []}
        return {
            entry["path"]: {**entry, "temporary": branch(preview["name"])}
            for entry in preview["repos"]
            if self.main.child(entry["path"]).branch() != entry["branch"]
        }

    def settled(self) -> None:
        preview = self.preview()
        if preview:
            raise Refused(f"{self.base} is showing a preview of {preview['name']}; detach it first")

    def tree(self, name: str) -> Repo:
        if not self.main.succeeds("check-ref-format", "--branch", name):
            raise Refused(f"{name} is not a usable branch name")
        return Repo(self.worktrees / name)

    def existing(self, name: str) -> Repo:
        tree = self.tree(name)
        if not (tree.path / ".git").exists():
            raise Refused(f"{tree.path} is not a worktree")
        return tree


@recorded("create")
def create(layout: Layout, name: str, snapshot: str | None = None) -> Path:
    main, tree = layout.main, layout.tree(name)
    if tree.path.exists():
        raise Refused(f"{tree.path} already exists")
    sources = list(beneath(main, layout.shown()))
    for source in sources:
        if source.repo.exists(f"refs/heads/{name}") or source.repo.git("for-each-ref", f"refs/worktrees/{name}/"):
            raise Refused(f"{source.repo.path} already has commits under the name {name}")
    if snapshot is not None:
        snapshot = snapshot.strip()
        if not snapshot:
            raise Refused("the snapshot needs a commit message")
        for source in sources:
            if not source.shown and CONFLICTS & set(source.repo.uncommitted().values()):
                raise Refused(f"unresolved conflicts in {source.repo.path}")
    moved = [f"+{source.head} {source.path}" for source in sources if source.recorded not in {None, source.head}]
    if moved:
        print(f"{layout.base} has not recorded these checkouts; the worktree starts from the recorded commits:", file=sys.stderr)
        print("\n".join(moved), file=sys.stderr)
    try:
        for source in sources:
            if snapshot is not None and source.dirty():
                capture(source, name, snapshot)
        start = main.commit(brought(name)) or sources[0].head
        main.git("worktree", "add", "--quiet", "--lock", "--reason", CREATING, "-b", name, str(tree.path), start)
        fill(tree, main, name, {source.repo.path: source.shown for source in sources if source.shown})
        include(tree, sources)
        main.git("worktree", "unlock", str(tree.path))
    except BaseException:
        main.run("worktree", "remove", "--force", "--force", str(tree.path))
        main.run("branch", "--quiet", "-D", name)
        for source in sources:
            source.repo.run("update-ref", "-d", brought(name))
        raise
    return tree.path


def capture(source: Source, name: str, message: str) -> None:
    repo, shown = source.repo, source.shown
    files = f"{shown['before']}^{{tree}}" if shown else contents(repo)
    repo.git("update-ref", brought(name), repo.git("commit-tree", files, "-p", source.head, "-m", message))


def freeze(source: Repo, message: str) -> str:
    if not source.dirty():
        return source.head()
    return source.git("commit-tree", contents(source), "-p", "HEAD", "-m", message)


def contents(source: Repo) -> str:
    with tempfile.TemporaryDirectory() as folder:
        index = Path(folder) / "index"
        shutil.copy(source.shared("index"), index)
        scratch = replace(source, index=str(index))
        apart = [f":(top,exclude,literal){module.path}" for module in source.submodules()]
        scratch.git("add", "--all", "--", ":/", *apart)
        return scratch.git("write-tree")


def fill(tree: Repo, source: Repo, name: str, shown: dict[Path, dict]) -> None:
    for module in tree.submodules():
        copy, original = tree.child(module.path), source.child(module.path)
        if not (original.path / ".git").exists():
            raise Refused(f"{original.path} is not checked out")
        borrow = [] if original.shallow() else ["--reference", str(original.path)]
        hooks, media = original.shared("hooks"), original.shared("lfs")
        tree.git(
            "-c", "protocol.file.allow=always",
            "-c", f"lfs.storage={media}",
            "-c", f"submodule.{module.name}.url={original.path}",
            "submodule", "--quiet", "update", "--init", *borrow, "--", module.path,
        )
        tree.git("config", f"submodule.{module.name}.active", "true")
        copy.git("config", "core.hooksPath", hooks)
        copy.git("config", "lfs.storage", media)
        start = "HEAD"
        if original.exists(brought(name)):
            copy.git("fetch", "--quiet", "--no-recurse-submodules", str(original.path), brought(name))
            start = "FETCH_HEAD"
        copy.git("switch", "--quiet", "-c", name, start)
        if original.path in shown:
            forget(copy, shown[original.path])
        fill(copy, original, name, shown)


def forget(copy: Repo, shown: dict) -> None:
    remote, own, temporary = copy.git("remote"), shown["branch"], shown["temporary"]
    copy.git("symbolic-ref", f"refs/remotes/{remote}/HEAD", f"refs/remotes/{remote}/{own}")
    copy.git("update-ref", "-d", f"refs/remotes/{remote}/{temporary}")
    if copy.exists(f"refs/heads/{temporary}"):
        copy.git("branch", "--quiet", "-D", temporary)
        copy.git("branch", "--quiet", "--track", own, f"{remote}/{own}")


def include(tree: Repo, sources: list[Source]) -> None:
    main, shown = sources[0].repo, sources[0].shown
    listing = main.path / ".worktreeinclude"
    if shown:
        text = main.run("show", f"{shown['before']}:.worktreeinclude").stdout
    else:
        text = listing.read_text() if listing.is_file() else ""
    listed = list(filter(None, map(str.strip, text.splitlines())))
    for path in listed:
        if (main.path / path).exists():
            (tree.path / path).parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["/bin/cp", "-Rc", str(main.path / path), str(tree.path / path)], check=True)
    for source in sources:
        if listed and source.shown:
            before = source.shown["before"]
            differing = source.repo.paths(before, contents(source.repo))
            within = {file for file in differing if any(Path(source.path, file).is_relative_to(path) for path in listed)}
            put_back(source.repo, before, within, tree.child(source.path).path)


def put_back(source: Repo, before: str, files: set[str], folder: Path) -> None:
    with tempfile.TemporaryDirectory() as scratch:
        lent = replace(source, index=str(Path(scratch) / "index"))
        lent.git("read-tree", before)
        kept = files & set(lent.git("ls-files", "-z").split("\0"))
        for file in files - kept:
            (folder / file).unlink(missing_ok=True)
        for file in kept:
            lent.git("checkout-index", "--force", f"--prefix={folder}/", "--", file)


@recorded("merge")
def merge(layout: Layout, name: str, squash: bool, delete: bool = False) -> None:
    layout.settled()
    main, tree = layout.main, layout.existing(name)
    pairs = list(descend(tree, main))
    for copy in [*(copy for copy, _ in pairs), tree]:
        if copy.dirty():
            raise Refused(f"uncommitted changes in {copy.path}")
    for target in [*(target for _, target in pairs), main]:
        if target.branch() is None:
            raise Refused(f"{target.path} is not on a branch")
    for copy, target in [*pairs, (tree, main)]:
        if waiting(copy, target, name) and any(state[0] not in " ?" and state[1] != " " for state in target.uncommitted().values()):
            raise Refused(f"partly staged files in {target.path}: stage or unstage them completely first")
    for copy, target in pairs:
        target.git("fetch", "--quiet", str(copy.path), f"+refs/heads/{name}:refs/heads/{name}")
        integrate(target, name, squash)
    integrate(main, name, squash)
    if delete:
        try:
            erase(layout, name, finished=True)
        except (Refused, GitError) as error:
            raise Refused(f"merged, but not deleted: {error}") from error


def squashed(name: str) -> str:
    return f"refs/worktrees/{name}/squashed"


def brought(name: str) -> str:
    return f"refs/snapshots/{name}"


def held(target: Repo, snapshot: str, shown: dict | None = None) -> bool:
    head = shown["head"] if shown else "HEAD"
    differing = target.paths(f"{snapshot}^", snapshot) & target.paths(head, snapshot)
    mine = target.paths(head, shown["before"]) if shown else target.uncommitted(renames=False).keys()
    return differing <= mine


def origin(copy: Repo, target: Repo, name: str, shown: dict | None = None, snapshot: bool = True) -> str:
    tip, head = copy.head(), shown["head"] if shown else target.head()
    if tip == head:
        return tip
    lent = replace(copy, borrowed=target.shared("objects"))
    base = lent.run("merge-base", head, tip).stdout.strip() or EMPTY_TREE
    landed, carried = target.commit(squashed(name)), target.commit(brought(name))
    if carried and not (snapshot and held(target, carried, shown)):
        carried = None
    for later in filter(None, [carried, landed]):
        if copy.contains(later, tip) and (base == EMPTY_TREE or lent.contains(base, later)):
            base = later
    return base


def waiting(copy: Repo, target: Repo, name: str) -> bool:
    snapshot = target.commit(brought(name))
    if snapshot is None or target.contains(snapshot) or not copy.contains(snapshot, name):
        return False
    return not landed(target, copy.commit(name), name)


def landed(target: Repo, commit: str, name: str) -> bool:
    snapshot = target.commit(brought(name))
    return (
        target.contains(commit)
        or (target.exists(squashed(name)) and target.contains(commit, squashed(name)))
        or (snapshot is not None and snapshot == target.commit(commit) and held(target, snapshot))
    )


def adopt(target: Repo, name: str) -> None:
    snapshot = target.commit(brought(name))
    if target.contains("HEAD", snapshot):
        tip = snapshot
    else:
        merged = target.run("merge-tree", "--write-tree", "HEAD", snapshot)
        if merged.returncode != 0:
            return
        tree = merged.stdout.split("\n", 1)[0]
        tip = target.git("commit-tree", tree, "-p", "HEAD", "-p", snapshot, "-m", f"Merge the snapshot of {name}")
    mine, changed = target.uncommitted(renames=False).keys(), target.paths("HEAD", tip)
    if not changed & mine:
        return
    target.git("reset", "--quiet", "--mixed", tip)
    clean = changed - mine
    kept = clean & set(target.git("ls-files", "-z").split("\0"))
    for path in clean - kept:
        (target.path / path).unlink(missing_ok=True)
    for path in kept:
        target.git("checkout-index", "--force", "--", path)


def integrate(target: Repo, name: str, squash: bool) -> None:
    if not landed(target, name, name):
        if waiting(target, target, name):
            adopt(target, name)
        try:
            target.git("merge", "--quiet", *(["--squash"] if squash else ["--no-edit"]), name)
        except GitError:
            if not settle(target):
                raise
            if not squash:
                target.git("commit", "--quiet", "--no-edit")
        if squash:
            if not target.succeeds("diff", "--cached", "--quiet"):
                target.git("commit", "--quiet", "-m", name)
            target.git("update-ref", squashed(name), name)
    record(target, name)


def settle(target: Repo) -> bool:
    conflicts = set(filter(None, target.git("diff", "--name-only", "--diff-filter=U", "-z").split("\0")))
    if not conflicts or not conflicts <= {module.path for module in target.submodules()}:
        return False
    target.git("add", "--", *conflicts)
    return True


def record(target: Repo, name: str) -> None:
    moved = [
        module.path
        for module in target.submodules()
        if not target.succeeds("diff", "--quiet", "--ignore-submodules=dirty", "--", module.path)
    ]
    if moved:
        target.git("commit", "--quiet", "-m", f"Record {name}", "--", *moved)


@recorded("delete")
def remove(layout: Layout, name: str, discard: bool = False, finished: bool = False) -> list[str]:
    return erase(layout, name, discard, finished)


def erase(layout: Layout, name: str, discard: bool = False, finished: bool = False) -> list[str]:
    layout.settled()
    main, tree = layout.main, layout.existing(name)
    pairs = list(descend(tree, main))
    if finished:
        for copy, target in [*pairs, (tree, main)]:
            heads = [copy.head()] if copy == tree else copy.git("for-each-ref", "--format=%(objectname)", "refs/heads").split()
            if not all(landed(target, commit, name) for commit in {copy.head(), *heads}):
                raise Refused(f"{copy.path} has commits that {layout.base} lacks")
    if not discard:
        for copy in [*(copy for copy, _ in pairs), tree]:
            if copy.dirty():
                raise Refused(f"uncommitted changes in {copy.path}")
        for copy, _ in pairs:
            if copy.exists("refs/stash"):
                raise Refused(f"stashed changes in {copy.path}")
    kept = []
    for copy, target in pairs:
        kept += save(copy, target, name)
    shutil.rmtree(layout.deleted, ignore_errors=True)
    layout.deleted.mkdir(exist_ok=True)
    aside = Path(tempfile.mkdtemp(dir=layout.deleted)) / "tree"
    tree.path.rename(aside)
    try:
        main.git("worktree", "remove", "--force", str(tree.path))
    except BaseException:
        aside.rename(tree.path)
        raise
    kept += drop(main, name)
    shutil.rmtree(layout.deleted, ignore_errors=True)
    if layout.deleted.exists():
        kept.append(f"files that could not be deleted yet in {layout.deleted}")
    return kept


def save(copy: Repo, target: Repo, name: str) -> list[str]:
    saved = f"refs/worktrees/{name}"
    target.git("fetch", "--quiet", str(copy.path), f"+refs/heads/*:{saved}/*", f"+HEAD:{saved}/HEAD")
    kept = []
    for ref in target.git("for-each-ref", "--format=%(refname)", f"{saved}/").splitlines():
        if ref == squashed(name):
            continue
        if landed(target, ref, name):
            target.git("update-ref", "-d", ref)
        else:
            kept.append(f"{ref} in {target.path}")
    return kept + drop(target, name)


def drop(target: Repo, name: str) -> list[str]:
    kept = []
    if target.exists(f"refs/heads/{name}"):
        if landed(target, name, name):
            target.git("branch", "--quiet", "-D", name)
        else:
            kept.append(f"branch {name} in {target.path}")
    snapshot = target.commit(brought(name))
    if snapshot:
        saved = target.git("for-each-ref", "--format=%(refname)", f"--contains={snapshot}", f"refs/worktrees/{name}/", f"refs/heads/{name}")
        if saved or landed(target, snapshot, name):
            target.git("update-ref", "-d", brought(name))
        else:
            kept.append(f"{brought(name)} in {target.path}")
    if target.exists(squashed(name)):
        target.git("update-ref", "-d", squashed(name))
    return kept
