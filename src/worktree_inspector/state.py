from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path

from .git import GitError, Repo
from .operations import CONFLICTS, CREATING, EMPTY_TREE, Layout, brought, origin
from .preview import moved

LARGEST_DIFF = 400_000
MOST_COMMITS = 50
MOST_HISTORY = 500


@dataclass(frozen=True)
class Worktree:
    name: str
    repo: Repo
    creating: bool


@dataclass(frozen=True)
class Place:
    path: str
    parent: "Place | None"
    repo: Repo
    original: Repo
    worktree: str | None
    shown: dict | None


def worktrees(layout: Layout) -> list[Worktree]:
    found = []
    for block in layout.main.git("worktree", "list", "--porcelain").split("\n\n"):
        lines = block.splitlines()
        path = Path(lines[0].removeprefix("worktree "))
        if path.is_relative_to(layout.worktrees) and path.exists():
            found.append(Worktree(str(path.relative_to(layout.worktrees)), Repo(path), f"locked {CREATING}" in lines))
    return found


def places(repo: Repo, original: Repo, worktree: str | None, preview: dict | None) -> list[Place]:
    shown = {entry["path"]: entry for entry in preview["repos"]} if preview else {}

    def visit(place: Place) -> list[Place]:
        found = [place]
        for module in place.repo.submodules():
            child = place.repo.child(module.path)
            if (child.path / ".git").exists():
                path = f"{place.path}/{module.path}".lstrip("/")
                found += visit(Place(path, place, child, place.original.child(module.path), worktree, shown.get(path)))
        return found

    return visit(Place("", None, repo, original, worktree, shown.get("")))


def fork(place: Place) -> tuple[str, int]:
    head = place.repo.head()
    if place.worktree is None:
        return place.shown["applied"] if place.shown else head, 0
    main = place.shown["head"] if place.shown else place.original.head()
    if head == main:
        return head, 0
    lent = replace(place.repo, borrowed=place.original.shared("objects"))
    base = origin(place.repo, place.original, place.worktree, place.shown)
    return base, int(lent.git("rev-list", "--count", f"{head}..{main}"))


def commits(repo: Repo, *selection: str) -> list[dict]:
    log = repo.git("log", "-z", "--format=%H%n%B", *selection)
    found = []
    for entry in filter(None, log.split("\0")):
        id, _, message = entry.partition("\n")
        found.append({"id": id, "message": message.strip()})
    return found


def changes(repo: Repo, base: str, loose: dict[str, str]) -> list[dict]:
    fields = iter(
        repo.git("diff", "--no-ext-diff", "--name-status", "-z", "-M", "--ignore-submodules=all", base).split("\0")
    )
    found = {}
    for state in filter(None, fields):
        origin = {"from": next(fields)} if state[0] in "RC" else {}
        path = next(fields)
        letter = "U" if loose.get(path) in CONFLICTS else state[0]
        found.setdefault(path, {"path": path, "state": letter, "uncommitted": path in loose, **origin})
    for path, state in loose.items():
        if state == "??":
            found[path] = {"path": path, "state": "?", "uncommitted": True}
    return sorted(found.values(), key=lambda file: file["path"])


def beneath(place: Place, entry: dict) -> dict:
    shown, parent = place.shown, place.parent
    head, recorded = shown["head"] if shown else entry["id"], True
    if parent:
        path = str(place.repo.path.relative_to(parent.repo.path))
        above = parent.shown["head"] if parent.shown else "HEAD"
        recorded = parent.repo.run("rev-parse", "--verify", "--quiet", f"{above}:{path}").stdout.strip() == head
    return {"recorded": recorded, "uncommitted": len(place.repo.paths(head, shown["before"])) if shown else entry["uncommitted"]}


def describe(place: Place) -> dict:
    repo, head, (base, behind) = place.repo, place.repo.head(), fork(place)
    loose = repo.uncommitted()
    recorded = head
    if place.parent:
        path = str(repo.path.relative_to(place.parent.repo.path))
        recorded = place.parent.repo.run("rev-parse", "--verify", "--quiet", f"HEAD:{path}").stdout.strip()
    entry = {
        "path": place.path,
        "parent": place.parent.path if place.parent else None,
        "branch": repo.branch(),
        **commits(repo, "-1", head)[0],
        "recorded": recorded == head,
        "uncommitted": len(loose),
        "files": changes(repo, base, loose),
    }
    if place.worktree is None and (place.shown or (place.parent and place.parent.shown)):
        entry["beneath"] = beneath(place, entry)
    if place.worktree is not None:
        span = head if base == EMPTY_TREE else f"{base}..{head}"
        entry["commits"] = [] if base == head else commits(repo, f"-{MOST_COMMITS}", span)
        entry["behind"] = behind
        entry["changed"] = bool(entry["commits"] or loose)
        carried = place.original.commit(brought(place.worktree))
        waiting = carried and repo.contains(carried) and not place.original.contains(carried, place.shown["head"] if place.shown else "HEAD")
        entry["snapshot"] = commits(repo, "-1", carried)[0]["message"] if waiting else None
    return entry


def showing(layout: Layout, preview: dict | None) -> dict | None:
    if preview is None:
        return None
    return {
        "name": preview["name"],
        "repos": [entry["path"] for entry in preview["repos"]],
        "moved": moved(layout, preview),
    }


def unless_gone[T](tree: Worktree, read: Callable[[], list[T]]) -> list[T]:
    try:
        return read()
    except (GitError, OSError):
        if tree.repo.path.exists():
            raise
        return []


def snapshot(layout: Layout) -> dict:
    main = layout.main
    if not (main.path / ".git").exists():
        return {"root": str(layout.root), "base": None, "preview": None, "ongoing": None, "worktrees": []}
    preview = layout.preview()
    found = worktrees(layout)
    with ThreadPoolExecutor(8) as pool:
        base = pool.submit(places, main, main, None, preview)
        walked = [None if tree.creating else pool.submit(places, tree.repo, main, tree.name, preview) for tree in found]
        groups = [base.result(), *(unless_gone(tree, group.result) if group else [] for tree, group in zip(found, walked))]
        mine, *described = [[pool.submit(describe, place) for place in group] for group in groups]
        repos = [entry.result() for entry in mine]
        copies = [unless_gone(tree, lambda: [entry.result() for entry in group]) for tree, group in zip(found, described)]
    return {
        "root": str(layout.root),
        "base": {"name": layout.base, "repos": repos},
        "preview": showing(layout, preview),
        "ongoing": layout.ongoing(),
        "worktrees": [
            {
                "name": tree.name,
                "creating": tree.creating,
                "finished": not tree.creating and not any(repo["changed"] for repo in group),
                "repos": group,
            }
            for tree, group in zip(found, copies)
            if tree.repo.path.exists()
        ],
    }


def references(repo: Repo) -> list[tuple[str, str, str]]:
    kinds = {"heads": "branch", "remotes": "remote", "tags": "tag"}
    listed = repo.git(
        "for-each-ref", "--format=%(objectname) %(*objectname) %(refname) %(symref)", *(f"refs/{kind}" for kind in kinds)
    )
    found = []
    for line in listed.splitlines():
        id, peeled, ref, symbolic = line.split(" ")
        _, kind, name = ref.split("/", 2)
        if not symbolic:
            found.append((peeled or id, kinds[kind], name))
    return found


def history(layout: Layout, path: str, limit: int) -> dict | None:
    main = layout.main
    place = next((place for place in places(main, main, None, None) if place.path == path), None)
    if place is None:
        return None
    repo, copies = place.repo, [(tree.name, tree.repo.child(path)) for tree in worktrees(layout) if not tree.creating]
    copies = [(name, copy) for name, copy in copies if (copy.path / ".git").exists()]
    marks = [(repo.head(), "base", layout.base), *((copy.head(), "worktree", name) for name, copy in copies)]
    if place.parent:
        inner = str(repo.path.relative_to(place.parent.repo.path))
        recorded = place.parent.repo.run("rev-parse", "--verify", "--quiet", f"HEAD:{inner}").stdout.strip()
        if recorded and recorded != marks[0][0]:
            marks.append((recorded, "recorded", "recorded"))
    upstream = repo.run("rev-parse", "--verify", "--quiet", "@{upstream}").stdout.strip()
    starts = {id for id, _, _ in marks} | ({upstream} if upstream else set())
    names = {name for name, _ in copies}
    marks += [mark for mark in references(repo) if not (mark[1] == "branch" and mark[2] in names)]
    lent = replace(repo, borrowed=":".join(copy.shared("objects") for _, copy in copies))
    limit = max(1, min(limit, MOST_HISTORY))
    log = lent.git("log", "-z", "--topo-order", f"-{limit + 1}", "--format=%H%n%P%n%B", *sorted(starts))
    found = []
    for entry in filter(None, log.split("\0")):
        id, parents, message = entry.split("\n", 2)
        here = [{"kind": kind, "name": name} for commit, kind, name in marks if commit == id]
        found.append({"id": id, "parents": parents.split(), "message": message.strip(), "marks": here})
    return {"commits": found[:limit], "more": len(found) > limit and limit < MOST_HISTORY}


def diff(layout: Layout, worktree: str | None, path: str, file: str) -> str | None:
    if worktree is None:
        tree = layout.main
    else:
        tree = next((found.repo for found in worktrees(layout) if found.name == worktree and not found.creating), None)
    if tree is None:
        return None
    place = next((place for place in places(tree, layout.main, worktree, layout.preview()) if place.path == path), None)
    if place is None:
        return None
    base, _ = fork(place)
    change = next((change for change in changes(place.repo, base, place.repo.uncommitted()) if change["path"] == file), None)
    if change is None:
        return None
    if change["state"] == "?":
        if (place.repo.path / file).lstat().st_size > LARGEST_DIFF:
            return "This new file is too large to show."
        text = place.repo.run("diff", "--no-ext-diff", "--no-index", "--", "/dev/null", file).stdout
    else:
        text = place.repo.git("diff", "--no-ext-diff", "-M", base, "--", *filter(None, [change.get("from"), file]))
    if len(text) > LARGEST_DIFF:
        return text[:LARGEST_DIFF] + "\n@@ the rest of this diff is not shown @@"
    return text
