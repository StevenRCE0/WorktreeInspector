import os
import shutil
import subprocess
import sys
from pathlib import Path

REPOS = ["Client", "Engine", "Library", "App"]
CANVAS = "App/Bundles/Canvas"
LFS = shutil.which("git-lfs") is not None


def isolate(root: Path) -> None:
    settings = root / "gitconfig"
    settings.write_text(
        "[user]\n\tname = Dummy\n\temail = dummy@example.com\n[protocol \"file\"]\n\tallow = always\n"
        "[filter \"lfs\"]\n\tclean = git-lfs clean -- %f\n\tsmudge = git-lfs smudge -- %f\n"
        "\tprocess = git-lfs filter-process\n\trequired = true\n"
    )
    os.environ.update(GIT_CONFIG_GLOBAL=str(settings), GIT_CONFIG_NOSYSTEM="1")


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def lines(repo: Path, *args: str) -> list[str]:
    result = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)
    return result.stdout.splitlines()


def commit(repo: Path, message: str, **files: str) -> str:
    for name, text in files.items():
        with (repo / f"{name}.swift").open("a") as file:
            file.write(text + "\n")
    git(repo, "add", "--all")
    git(repo, "commit", "--quiet", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def build(root: Path) -> None:
    main = root / "Main"
    main.mkdir()
    canvas = root / "Canvas"
    source = root / "Engine"
    for repo in [canvas, source, *(main / name for name in REPOS if name != "Engine")]:
        git(root, "init", "--quiet", "-b", "main", str(repo))
        commit(repo, f"Start {repo.name}", File="let one = 1\nlet two = 2\nlet three = 3", Other="struct Other {}")
        git(repo, "remote", "add", "origin", f"https://example.invalid/{repo.name}.git")
    git(main / REPOS[0], "branch", "--quiet", "-m", "stable")

    git(source, "config", "-f", ".gitmodules", "submodule.stale.path", "stale")
    git(source, "config", "-f", ".gitmodules", "submodule.stale.url", "https://example.invalid/stale.git")
    (source / ".gitignore").write_text("Engine.xcframework/\n")
    commit(source, "Ignore the framework")
    engine = main / "Engine"
    git(root, "clone", "--quiet", "--depth", "1", source.as_uri(), str(engine))
    git(engine, "remote", "set-url", "origin", "https://example.invalid/Engine.git")
    (engine / "Engine.xcframework").mkdir()
    (engine / "Engine.xcframework/Engine").write_text("binary")

    app = main / "App"
    git(app, "submodule", "--quiet", "add", str(canvas), "Bundles/Canvas")
    if LFS:
        (app / ".gitattributes").write_text("*.mp3 filter=lfs diff=lfs merge=lfs -text\n")
        (app / "send.mp3").write_bytes(b"sound" * 100)
    commit(app, "Add Canvas")

    git(main, "init", "--quiet", "-b", "main")
    for name in REPOS:
        git(main, "submodule", "--quiet", "add", f"https://example.invalid/{name}.git", name)
        git(main, "config", "-f", ".gitmodules", f"submodule.{name}.ignore", "dirty")
    (main / "Product.xcworkspace").mkdir()
    (main / "Product.xcworkspace/contents.xcworkspacedata").write_text("<Workspace/>\n")
    (main / ".gitignore").write_text("DerivedData/\n")
    (main / ".worktreeinclude").write_text("Engine/Engine.xcframework\n")
    git(main, "add", "--all")
    git(main, "commit", "--quiet", "-m", "Start Main")


def demonstrate(root: Path) -> None:
    from worktree_inspector import operations
    from worktree_inspector.operations import Layout

    layout = Layout(root)
    main = root / "Main"
    for name in ["fix-send-queue", "canvas-export"]:
        operations.create(layout, name)
    queue, export = root / "Worktrees/fix-send-queue", root / "Worktrees/canvas-export"
    commit(queue / "Library", "Retry sends after reconnecting\n\nThe queue keeps its order when the connection comes back, and gives up\nafter three attempts instead of waiting on a timer that nothing cancels.", File="let retries = 3")
    commit(queue / "Library", "Drop the stale send timer", Other="struct Queue {}")
    (queue / "App/File.swift").write_text("let one = 1\nlet two = 22\nlet three = 3\n")
    (queue / "App/SendBadge.swift").write_text("struct SendBadge {\n    let count: Int\n}\n")
    commit(export / CANVAS, "Export the canvas as SVG", File="let format = \"svg\"")
    commit(export / "App", "Add the export command", Other="struct ExportCommand {}")
    operations.create(layout, "docs")
    commit(main / "Client", "Decode tool parts", File="let parts = []")
    (main / "Library/Other.swift").write_text("struct Other {\n    let mine = true\n}\n")
    (main / "App/Notes.swift").write_text("let draft = true\n")


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    target = Path(sys.argv[1]).resolve()
    target.mkdir(parents=True)
    isolate(target)
    build(target)
    demonstrate(target)
