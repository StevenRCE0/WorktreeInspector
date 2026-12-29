import argparse
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

from . import operations, preview, process, server, xcode
from .git import GitError
from .operations import Layout, Refused
from .web import HOST


def workspace(folder: Path, base: str) -> Layout:
    for candidate in [folder, *folder.parents]:
        layout = Layout(candidate, base)
        if (layout.main.path / ".git").is_dir() and (layout.main.path / ".gitmodules").is_file():
            return layout
    raise Refused(f"there is no {base} repository with submodules in {folder} or above it")


def arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="worki", description="Without a command, opens the page, starting it if needed.")
    parser.add_argument("--base", default="Main", help="the repository the worktrees start from")
    parser.set_defaults(folder=".", host=None, called=None)
    inside = argparse.ArgumentParser(add_help=False)
    inside.add_argument("--in", dest="folder", default=".", metavar="FOLDER", help="the workspace, the current folder by default")
    commands = parser.add_subparsers(dest="command")
    reach = "also listen on this address, or 0.0.0.0 for all; anyone who can reach it can use the page"
    for command, purpose in [
        ("open", "open the page, starting it in the background if needed"),
        ("stop", "stop the page"),
        ("run", "run the page in this terminal, through worki serve if that is running, or else on a port of its own"),
    ]:
        page = commands.add_parser(command, help=purpose)
        page.add_argument("folder", nargs="?", default=".", help="the workspace, the current folder by default")
        if command != "stop":
            page.add_argument("--name", dest="called", help="the project's name in the address, its folder's name by default")
            page.add_argument("--host", metavar="ADDRESS", help=reach)

    serve = commands.add_parser("serve", help="run the coordinator in this terminal: one port for every project")
    serve.add_argument("--port", type=int, default=process.PORTS[0])
    serve.add_argument("--host", metavar="ADDRESS", default=HOST, help=reach)

    create = commands.add_parser("create", parents=[inside], help="make Worktrees/<name> from the commits the base records")
    create.add_argument("name")
    create.add_argument("--snapshot", nargs="?", const="", metavar="MESSAGE", help="bring the base's uncommitted files along as a commit")

    merge = commands.add_parser("merge", parents=[inside], help="merge a worktree's commits into the base's repos")
    merge.add_argument("name")
    merge.add_argument("--squash", action="store_true", help="land each repo's commits as one")
    merge.add_argument("--delete", action="store_true", help="delete the worktree afterwards")

    attach = commands.add_parser("attach", parents=[inside], help="show a worktree on the base for testing, on temporary branches")
    attach.add_argument("name")
    attach.add_argument("--aside", action="store_true", help="set the base's uncommitted files aside until it is detached")

    for command, purpose in [
        ("detach", "end the preview and put the base back exactly as it was"),
        ("update", "attach the previewed worktree again as it is now"),
    ]:
        ending = commands.add_parser(command, parents=[inside], help=purpose)
        ending.add_argument("--message", help="commit edits made during the preview to the worktree")
        ending.add_argument("--discard", action="store_true", help="throw away edits made during the preview")

    remove = commands.add_parser("remove", parents=[inside], help="save unmerged commits, then delete the worktree")
    remove.add_argument("name")
    remove.add_argument("--discard", action="store_true", help="delete uncommitted and stashed changes too")

    build = commands.add_parser("build", parents=[inside], help="run xcodebuild in a worktree with its own DerivedData and the shared cache")
    build.add_argument("name")
    build.add_argument("arguments", nargs=argparse.REMAINDER, help="passed to xcodebuild, such as -scheme App build")
    return parser.parse_args()


def main() -> None:
    options = arguments()
    try:
        if options.command == "serve":
            return process.serve(options.port, options.host)
        layout = replace(workspace(Path(options.folder).resolve(), options.base), called=options.called)
        if options.called is not None and ("/" in options.called or options.called in {"", ".", ".."}):
            raise Refused(f"{options.called!r} is not a usable project name")
        match options.command:
            case None | "open":
                print(process.open_page(layout, options.host))
            case "stop":
                process.stop(layout)
            case "create":
                message = options.snapshot if options.snapshot != "" else f"Snapshot for {options.name}"
                print(operations.create(layout, options.name, message))
            case "merge":
                operations.merge(layout, options.name, options.squash, options.delete)
            case "attach":
                for path in preview.attach(layout, options.name, options.aside):
                    print(path or layout.base)
            case "detach":
                preview.detach(layout, options.message, options.discard)
            case "update":
                preview.update(layout, options.message, options.discard)
            case "remove":
                for line in operations.remove(layout, options.name, options.discard):
                    print(f"kept {line}")
            case "build":
                sys.exit(xcode.build(layout, options.name, options.arguments))
            case "run":
                process.allowed(options.host)
                if process.running(layout):
                    raise Refused("the page is already running")
                server.run(layout, options.host)
    except (Refused, GitError, subprocess.CalledProcessError) as error:
        sys.exit(f"worki: {error}")
    except KeyboardInterrupt:
        sys.exit(130)
