import os
import sys
import unittest
from unittest import mock

from case import Case

from worktree_inspector import cli


class Build(Case):
    def run_cli(self, *arguments: str) -> int:
        command, *others = arguments
        with mock.patch.object(sys, "argv", ["worki", command, "--in", str(self.root), *others]):
            with self.assertRaises(SystemExit) as ended:
                cli.main()
        return ended.exception.code

    def test_passes_arguments_and_keeps_output_in_the_worktree(self) -> None:
        tree = self.create("alpha")
        tools = self.root / "tools"
        tools.mkdir()
        fake = tools / "xcodebuild"
        fake.write_text('#!/bin/sh\nmkdir DerivedData\nprintf "%s\\n" "$PWD" "$@" > "$OUT"\nexit 65\n')
        fake.chmod(0o755)
        seen = self.root / "seen"
        with mock.patch.dict(os.environ, {"PATH": f"{tools}:{os.environ['PATH']}", "OUT": str(seen)}):
            self.assertEqual(self.run_cli("build", "alpha", "-scheme", "App", "build"), 65)
        lines = seen.read_text().splitlines()
        self.assertEqual(lines[0], str(tree))
        self.assertIn(str(tree / "Product.xcworkspace"), lines)
        self.assertIn(str(tree / "DerivedData"), lines)
        self.assertIn(f"SWIFT_OTHER_PREFIX_MAPPINGS={tree}=/^wt", lines)
        self.assertEqual(lines[lines.index("-scheme") + 1 :][:2], ["App", "build"])
        self.assertEqual(self.remove("alpha"), [])
        self.assertFalse(tree.exists())

    def test_refuses_without_a_worktree(self) -> None:
        self.assertIn("is not a worktree", self.run_cli("build", "missing", "build"))


if __name__ == "__main__":
    unittest.main()
