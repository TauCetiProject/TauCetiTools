#!/usr/bin/env python3
"""Reject source lines longer than 100 characters, with exemptions for Verso docstrings.

This replaces Mathlib's `linter.style.longLine`, which TauCeti turns off in its lakefile. Like that
linter, it counts characters, and it allows lines that contain a URL (`http`) and import lines. It
also allows three kinds of docstring line that cannot be wrapped:

* a line holding a single role or code span, with optional surrounding punctuation and an optional
  list marker (``* ``, ``- ``, ``1. ``), such as ``{name}`Some.very.long.declaration_name`,`` or
  ``* {forward}`Some.very.long.declaration_name`:``: a role's code may not span lines;
* a line holding a single formula, ``$`...` `` or ``$$`...` ``, with optional surrounding
  punctuation: Verso maths may not span lines either;
* a row of a ```` ```table ```` code block, since each table row is one line.

Usage: long_lines.py FILE... (or NUL-separated paths on standard input with --stdin0).
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

MAX_LENGTH = 100
IMPORT = re.compile(r"^(?:public\s+)?(?:meta\s+)?import\s")
# An optional list marker, optional opening punctuation, an optional role such as `{name (full := X)}` or maths marker `$` or
# `$$`, one code span, then optional closing punctuation and an optional comment terminator. A
# formula cannot be wrapped any more than a role's code can.
SOLE_ROLE = re.compile(
    r"^(?:(?:[*+-]|\d+[.)])\s+)?[(\[]*(?:\{[^{}`]*\}|\$\$?)?(?P<tick>`+)(?:(?!(?P=tick)).)+(?P=tick)[\])}.,;:!?]*(?:\s*-/)?$"
)
DOC_START = re.compile(r"/--|/-!")


def long_lines(text: str) -> list[tuple[int, int]]:
    """The (line number, length) of each disallowed long line."""
    out = []
    in_doc = False
    fence: str | None = None  # the opening fence of the code block we are in, if any
    in_table = False
    for number, line in enumerate(text.split("\n"), start=1):
        stripped = line.strip()
        was_doc = in_doc
        if not in_doc and DOC_START.search(line):
            in_doc = True
            was_doc = True
        if was_doc:
            match = re.match(r"^(`{3,})(\w*)", stripped)
            if fence is None and match:
                fence = match.group(1)
                in_table = match.group(2) == "table"
            elif fence is not None and stripped.startswith(fence) and stripped.strip("`") == "":
                fence = None
                in_table = False
        if len(line) > MAX_LENGTH and "http" not in line and not IMPORT.match(line):
            exempt = was_doc and (
                (in_table and stripped.startswith("|")) or bool(SOLE_ROLE.match(stripped))
            )
            if not exempt:
                out.append((number, len(line)))
        if in_doc and fence is None and "-/" in line and not (
            DOC_START.search(line) and line.rindex("-/") < DOC_START.search(line).end()
        ):
            in_doc = False
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("files", nargs="*", type=Path)
    parser.add_argument("--stdin0", action="store_true", help="read NUL-separated paths from stdin")
    args = parser.parse_args(argv)
    files = list(args.files)
    if args.stdin0:
        files += [Path(p) for p in sys.stdin.buffer.read().decode().split("\0") if p]
    status = 0
    for path in files:
        for number, length in long_lines(path.read_text(encoding="utf-8")):
            print(f"{path}:{number}: line has {length} characters, more than {MAX_LENGTH}")
            status = 1
    return status


if __name__ == "__main__":
    raise SystemExit(main())
