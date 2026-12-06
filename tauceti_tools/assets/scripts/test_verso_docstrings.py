"""Tests for the check of Markdown habits in Verso docstrings."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from verso_docstrings import problems  # noqa: E402

VERSO = "set_option doc.verso true\n\n"


def lines(text: str, base: str | None = None) -> list[int]:
    return [n for n, _ in problems(VERSO + text, base)]


class VersoDocstrings(unittest.TestCase):
    def test_only_verso_files(self) -> None:
        self.assertEqual(problems("/-- $x$ and **b** -/\n"), [])

    def test_verso_constructs_pass(self) -> None:
        text = ("/--\nMaths $`x^2` and $$`\\sum_i i`, *bold*, _emph_, a [link](https://a.b),\n"
                "{url}`https://a.b`, code `$x$ **y** <https://a.b>` and \\$5.\n\n"
                "```table\n| a | b |\n|---|---|\n```\n\n```lean\n#check $x$\n```\n-/\n")
        self.assertEqual(lines(text), [])

    def test_markdown_habits_fail(self) -> None:
        text = ("/--\nInline $x^2$.\n\n$$\\sum_i i$$\n\nSee <https://a.b>.\n\nA **bold** word.\n\n"
                "| a | b |\n|---|---|\n-/\n")
        self.assertEqual(lines(text), [4, 6, 8, 10, 12, 13])

    def test_outside_docstrings_ignored(self) -> None:
        self.assertEqual(lines("-- $x$ **y**\ndef f := 1 -- | a |\n"), [])

    def test_unconverted_emphasis(self) -> None:
        base = "/-- An *important* point and a *changed* one. -/\n"
        text = "/-- An *important* point and a _changed_ one. -/\n"
        found = problems(VERSO + text, base)
        self.assertEqual(len(found), 1)
        self.assertIn("_important_", found[0][1])


if __name__ == "__main__":
    unittest.main()
