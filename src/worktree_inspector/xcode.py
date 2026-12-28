import subprocess
from pathlib import Path

from .operations import Layout, Refused

CACHE = Path.home() / "Library/Developer/Xcode/DerivedData/CompilationCache.noindex"


def command(tree: Path, arguments: list[str]) -> list[str]:
    workspaces = list(tree.glob("*.xcworkspace"))
    if len(workspaces) != 1:
        raise Refused(f"expected one workspace in {tree}, found {len(workspaces)}")
    return [
        "xcodebuild",
        "-workspace", str(workspaces[0]),
        "-derivedDataPath", str(tree / "DerivedData"),
        "-disableAutomaticPackageResolution",
        *arguments,
        "COMPILATION_CACHE_ENABLE_CACHING=YES",
        f"COMPILATION_CACHE_CAS_PATH={CACHE}",
        "SWIFT_ENABLE_PREFIX_MAPPING=YES",
        "SWIFT_ENABLE_PROJECT_PREFIX_MAPPING=YES",
        "CLANG_ENABLE_PREFIX_MAPPING=YES",
        "CLANG_ENABLE_PROJECT_PREFIX_MAPPING=YES",
        f"SWIFT_OTHER_PREFIX_MAPPINGS={tree}=/^wt",
        f"CLANG_OTHER_PREFIX_MAPPINGS={tree}=/^wt",
        "COMPILER_INDEX_STORE_ENABLE=NO",
        "INDEX_ENABLE_DATA_STORE=NO",
    ]


def build(layout: Layout, name: str, arguments: list[str]) -> int:
    tree = layout.existing(name).path
    return subprocess.run(command(tree, arguments), cwd=tree).returncode
