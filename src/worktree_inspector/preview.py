import functools
import json
import os
import shutil
import tempfile
from dataclasses import replace
from pathlib import Path

from .git import GitError, Repo
from .operations import CONFLICTS, Layout, Refused, contents, descend, freeze, origin, recorded

BEFORE, LAYER, APPLIED, EDITS = (f"refs/preview/{name}" for name in ("before", "layer", "applied", "edits"))


def branch(name: str) -> str:
    return f"preview/{name}"


def pinned(repo: Repo, source: str, links: dict[str, str]) -> str:
    if not links:
        return repo.git("rev-parse", f"{source}^{{tree}}")
    with tempfile.TemporaryDirectory() as folder:
        scratch = replace(repo, index=str(Path(folder) / "index"))
        scratch.git("read-tree", source)
        for path, commit in links.items():
            scratch.git("update-index", "--add", "--cacheinfo", f"160000,{commit},{path}")
        return scratch.git("write-tree")


def compose(copy: Repo, target: Repo, name: str, aside: bool) -> dict | None:
    before = freeze(target, f"Before the preview of {name}")
    layer = freeze(copy, f"Uncommitted work in {name}")
    base = origin(copy, target, name, snapshot=not aside)
    if copy.shared("objects") != target.shared("objects"):
        copy.git("update-ref", LAYER, layer)
        target.git("fetch", "--quiet", "--no-recurse-submodules", str(copy.path), f"+{LAYER}:{LAYER}")
        copy.git("update-ref", "-d", LAYER)
    links = {module.path: target.git("rev-parse", f"{before}:{module.path}") for module in target.submodules()}
    old, mine, theirs = (pinned(target, source, links) for source in (base, "HEAD" if aside else before, layer))
    if old == theirs and mine == pinned(target, before, links):
        target.run("update-ref", "-d", LAYER)
        return None
    merged = target.run("merge-tree", "--write-tree", "--name-only", "--no-messages", f"--merge-base={old}", mine, theirs)
    tree, *clashes = merged.stdout.splitlines()
    if merged.returncode != 0:
        target.run("update-ref", "-d", LAYER)
        hint = "; set the uncommitted files there aside to preview it" if target.dirty() and not aside else ""
        raise Refused(f"{name} and {target.path} change the same lines in {', '.join(dict.fromkeys(clashes))}{hint}")
    applied = target.git("commit-tree", tree, "-p", before, "-p", layer, "-m", f"Preview of {name}")
    return {"branch": target.branch(), "head": target.head(), "before": before, "applied": applied}


def signature(copy: Repo) -> tuple:
    marks = []
    for path, state in sorted(copy.uncommitted(renames=False).items()):
        file = copy.path / path
        seen = file.lstat() if file.is_symlink() or file.exists() else None
        marks.append((path, state, seen and (seen.st_mtime_ns, seen.st_size, seen.st_mode)))
    return copy.head(), *marks


@functools.lru_cache(maxsize=64)
def contents_at(copy: Repo, _: tuple) -> str:
    return contents(copy)


def look(copy: Repo) -> str:
    return contents_at(copy, signature(copy))


def moved(layout: Layout, preview: dict) -> list[str]:
    tree, found = Repo(layout.worktrees / preview["name"]), []
    for path, seen in preview["seen"].items():
        copy = tree.child(path)
        if (copy.path / ".git").exists():
            now = look(copy)
            if now != seen and copy.paths(seen, now):
                found.append(path)
    return found


@recorded("attach")
def attach(layout: Layout, name: str, aside: bool = False) -> list[str]:
    return put(layout, name, aside)


@recorded("detach")
def detach(layout: Layout, message: str | None = None, discard: bool = False) -> None:
    take(layout, message, discard)


@recorded("update")
def update(layout: Layout, message: str | None = None, discard: bool = False) -> list[str]:
    preview = take(layout, message, discard)
    try:
        return put(layout, preview["name"], preview["aside"])
    except (Refused, GitError) as error:
        raise Refused(f"detached, but not attached again: {error}") from error


def put(layout: Layout, name: str, aside: bool) -> list[str]:
    layout.settled()
    main, tree = layout.main, layout.existing(name)
    pairs = [*descend(tree, main), (tree, main)]
    for _, target in pairs:
        if target.branch() is None:
            raise Refused(f"{target.path} is not on a branch")
        if CONFLICTS & set(target.uncommitted().values()):
            raise Refused(f"unresolved conflicts in {target.path}")
        if target.exists(f"refs/heads/{branch(name)}"):
            raise Refused(f"{target.path} already has a branch named {branch(name)}")
    entries, seen = [], {}
    for copy, target in pairs:
        path = "" if target == main else str(target.path.relative_to(main.path))
        seen[path] = look(copy)
        entry = compose(copy, target, name, aside)
        if entry:
            entries.append({"path": path, **entry})
    if not entries:
        raise Refused(f"{name} has nothing that {layout.base} lacks")
    layout.record.write_text(json.dumps({"name": name, "aside": aside, "repos": entries, "seen": seen}, indent=2) + "\n")
    try:
        for entry in entries:
            show(main.child(entry["path"]), entry, name)
    except BaseException:
        restore(layout, name, entries)
        raise
    return [entry["path"] for entry in entries]


def show(target: Repo, entry: dict, name: str) -> None:
    shutil.copy2(target.shared("index"), target.shared("preview-index"))
    target.git("update-ref", BEFORE, entry["before"])
    target.git("update-ref", APPLIED, entry["applied"])
    target.git("update-ref", f"refs/heads/{branch(name)}", entry["before"])
    target.git("symbolic-ref", "HEAD", f"refs/heads/{branch(name)}")
    target.git("reset", "--quiet", "--mixed")
    target.git("reset", "--quiet", "--keep", entry["applied"])


def edited(target: Repo, entry: dict) -> str | None:
    now = freeze(target, "Edits made during the preview")
    return now if target.paths(entry["applied"], now) and target.paths(entry["before"], now) else None


def take(layout: Layout, message: str | None, discard: bool) -> dict:
    preview = layout.preview()
    if preview is None:
        raise Refused(f"{layout.base} is not showing a preview")
    name, entries = preview["name"], preview["repos"]
    targets = [(layout.main.child(entry["path"]), entry) for entry in entries]
    for target, entry in targets:
        if target.branch() not in {branch(name), entry["branch"]}:
            raise Refused(f"{target.path} has left the branch {branch(name)}; switch back to it first")
    edits = [
        (target, entry, now)
        for target, entry in targets
        if target.branch() == branch(name) and (now := edited(target, entry))
    ]
    if edits and not discard:
        if not (message or "").strip():
            raise Refused("edited during the preview: " + ", ".join(str(target.path) for target, _, _ in edits))
        give(layout, name, edits, message.strip())
    restore(layout, name, entries)
    return preview


def give(layout: Layout, name: str, edits: list[tuple[Repo, dict, str]], message: str) -> None:
    tree, ready = layout.existing(name), []
    for target, entry, now in edits:
        copy = tree.child(entry["path"])
        changed = target.paths(entry["applied"], now)
        if changed & copy.uncommitted(renames=False).keys():
            raise Refused(f"{copy.path} has uncommitted changes in the files you edited; commit them there first")
        lent = replace(target, borrowed=copy.shared("objects"))
        merged = lent.run("merge-tree", "--write-tree", "--no-messages", f"--merge-base={entry['applied']}", copy.head(), now)
        if merged.returncode != 0:
            raise Refused(f"your edits in {target.path} do not fit {name}, because they build on uncommitted work in {layout.base}")
        if merged.stdout.split()[0] != copy.git("rev-parse", "HEAD^{tree}"):
            commit = target.git("commit-tree", f"{now}^{{tree}}", "-p", entry["applied"], "-m", message)
            ready.append((target, copy, commit))
    for target, copy, commit in ready:
        target.git("update-ref", EDITS, commit)
        copy.git("fetch", "--quiet", "--no-recurse-submodules", str(target.path), EDITS)
        copy.git("cherry-pick", "FETCH_HEAD")


def restore(layout: Layout, name: str, entries: list[dict]) -> None:
    for entry in entries:
        target = layout.main.child(entry["path"])
        index = Path(target.shared("preview-index"))
        if target.branch() == branch(name):
            target.git("reset", "--quiet", "--mixed", freeze(target, "Left behind"))
            target.git("reset", "--quiet", "--keep", entry["before"])
            target.git("symbolic-ref", "HEAD", f"refs/heads/{entry['branch']}")
            os.replace(index, target.shared("index"))
            target.run("update-index", "-q", "--refresh")
        index.unlink(missing_ok=True)
        for ref in [f"refs/heads/{branch(name)}", BEFORE, LAYER, APPLIED, EDITS]:
            target.run("update-ref", "-d", ref)
    layout.record.unlink()
