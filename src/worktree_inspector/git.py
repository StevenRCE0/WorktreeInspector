import os
import subprocess
from dataclasses import dataclass
from pathlib import Path


class GitError(Exception):
    pass


@dataclass(frozen=True)
class Submodule:
    name: str
    path: str


@dataclass(frozen=True)
class Repo:
    path: Path
    borrowed: str = ""
    index: str = ""

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(self.path), *args],
            capture_output=True,
            text=True,
            errors="replace",
            env={
                **os.environ,
                "GIT_OPTIONAL_LOCKS": "0",
                "GIT_ALTERNATE_OBJECT_DIRECTORIES": self.borrowed,
                **({"GIT_INDEX_FILE": self.index} if self.index else {}),
            },
        )

    def git(self, *args: str) -> str:
        result = self.run(*args)
        if result.returncode != 0:
            detail = "\n".join(filter(None, [result.stdout.strip(), result.stderr.strip()]))
            raise GitError(f"{self.path}: {detail or 'git ' + ' '.join(args) + ' failed'}")
        return result.stdout.rstrip("\n")

    def succeeds(self, *args: str) -> bool:
        return self.run(*args).returncode == 0

    def child(self, path: str) -> "Repo":
        return Repo(self.path / path)

    def commit(self, ref: str) -> str | None:
        return self.run("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").stdout.strip() or None

    def paths(self, *args: str) -> set[str]:
        return set(filter(None, self.git("diff", "--name-only", "--no-renames", "--ignore-submodules=all", "-z", *args).split("\0")))

    def head(self) -> str:
        return self.git("rev-parse", "HEAD")

    def branch(self) -> str | None:
        return self.run("symbolic-ref", "--quiet", "--short", "HEAD").stdout.strip() or None

    def shared(self, name: str) -> str:
        return self.git("rev-parse", "--path-format=absolute", "--git-path", name)

    def shallow(self) -> bool:
        return self.git("rev-parse", "--is-shallow-repository") == "true"

    def exists(self, ref: str) -> bool:
        return self.succeeds("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")

    def contains(self, commit: str, tip: str = "HEAD") -> bool:
        return self.succeeds("merge-base", "--is-ancestor", commit, tip)

    def dirty(self) -> bool:
        return bool(self.git("status", "--porcelain", "--ignore-submodules=all"))

    def uncommitted(self, renames: bool = True) -> dict[str, str]:
        flags = [] if renames else ["--no-renames"]
        listed = self.git("status", "--porcelain", "-z", "--untracked-files=all", "--ignore-submodules=all", *flags)
        fields, found = iter(listed.split("\0")), {}
        for field in filter(None, fields):
            found[field[3:]] = field[:2]
            if "R" in field[:2] or "C" in field[:2]:
                next(fields)
        return found

    def submodules(self, commit: str | None = None) -> list[Submodule]:
        if not (commit or (self.path / ".gitmodules").is_file()):
            return []
        listing = ["--blob", f"{commit}:.gitmodules"] if commit else ["-f", ".gitmodules"]
        listed = self.run("config", "-z", *listing, "--get-regexp", r"^submodule\..*\.path$").stdout
        recorded = {
            entry.split("\t", 1)[1]
            for entry in self.git(*(["ls-tree", "-r", "-z", commit] if commit else ["ls-files", "-s", "-z"])).split("\0")
            if entry.startswith("160000 ")
        }
        found = []
        for entry in filter(None, listed.split("\0")):
            key, path = entry.split("\n", 1)
            if path in recorded:
                found.append(Submodule(key.removeprefix("submodule.").removesuffix(".path"), path))
        return found
