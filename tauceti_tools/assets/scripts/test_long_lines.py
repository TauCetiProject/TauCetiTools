"""Tests for the long-line check that replaces Mathlib's `linter.style.longLine`."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from long_lines import long_lines  # noqa: E402

LONG_NAME = "Some.namespace." + "very_long_declaration_name_" * 4


class LongLines(unittest.TestCase):
    def test_short_lines_pass(self) -> None:
        self.assertEqual(long_lines("theorem foo : True := trivial\n"), [])

    def test_long_code_line_fails(self) -> None:
        line = "theorem foo : " + "True ∧ " * 20 + "True := by simp"
        self.assertEqual(long_lines(line), [(1, len(line))])

    def test_counts_characters_not_bytes(self) -> None:
        self.assertEqual(long_lines("-- " + "α" * 97), [])
        self.assertEqual(len(long_lines("-- " + "α" * 98)), 1)

    def test_urls_and_imports_pass(self) -> None:
        self.assertEqual(long_lines("-- see https://example.com/" + "x" * 100), [])
        self.assertEqual(long_lines("public import " + "A." * 60 + "B"), [])

    def test_sole_role_in_docstring_passes(self) -> None:
        for line in [
            f"{{name}}`{LONG_NAME}`,",
            f"  ({{forward}}`{LONG_NAME}`).",
            f"{{name (full := {LONG_NAME})}}`short`",
            f"`{LONG_NAME}` -/",
            f"* {{forward}}`{LONG_NAME}`:",
            f"  - {{name}}`{LONG_NAME}`,",
            f"1. {{name}}`{LONG_NAME}`",
        ]:
            with self.subTest(line=line):
                self.assertGreater(len(line), 100)
                self.assertEqual(long_lines(f"/--\nText\n{line}\n-/\ndef x := 1\n"), [])

    def test_sole_formula_in_docstring_passes(self) -> None:
        formula = r"\log \|\Gamma(\sigma + i t)\| = " + r"-\frac{\pi}{4} |t| + " * 6 + "O(1)"
        for line in [f"$$`{formula}`", f"  $`{formula}`,", f"$$`{formula}` -/"]:
            with self.subTest(line=line):
                self.assertGreater(len(line), 100)
                self.assertEqual(long_lines(f"/--\nText\n{line}\n-/\ndef x := 1\n"), [])

    def test_formula_with_prose_fails(self) -> None:
        line = "so that $`" + "x + " * 25 + "y` holds"
        self.assertEqual(long_lines(f"/--\n{line}\n-/\n"), [(2, len(line))])

    def test_role_with_prose_fails(self) -> None:
        line = f"See {{name}}`{LONG_NAME}`."
        self.assertEqual(long_lines(f"/--\n{line}\n-/\n"), [(2, len(line))])

    def test_list_item_with_prose_fails(self) -> None:
        line = f"* {{forward}}`{LONG_NAME}`: the main theorem."
        self.assertEqual(long_lines(f"/--\n{line}\n-/\n"), [(2, len(line))])

    def test_sole_role_outside_docstring_fails(self) -> None:
        line = f"-- {{name}}`{LONG_NAME}`"
        self.assertEqual(long_lines(line), [(1, len(line))])

    def test_table_rows_pass_only_inside_table_blocks(self) -> None:
        row = "| " + " | ".join(["$`x^2 + y^2`"] * 10) + " |"
        self.assertGreater(len(row), 100)
        table = f"/-!\n```table\n| a |\n|---|\n{row}\n```\n-/\n"
        self.assertEqual(long_lines(table), [])
        other = f"/-!\n```\n{row}\n```\n-/\n"
        self.assertEqual(long_lines(other), [(3, len(row))])
        after = f"/-!\n```table\n| a |\n|---|\n```\n{row}\n-/\n"
        self.assertEqual(long_lines(after), [(6, len(row))])

    def test_docstring_ends(self) -> None:
        line = f"{{name}}`{LONG_NAME}`"
        self.assertEqual(long_lines(f"/-- Short. -/\n{line}\n"), [(2, len(line))])


if __name__ == "__main__":
    unittest.main()
