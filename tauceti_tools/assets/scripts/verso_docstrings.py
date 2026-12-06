#!/usr/bin/env python3
"""Reject Markdown habits that compile in Verso docstrings but render wrongly.

Verso docstrings (files with `set_option doc.verso true`) parse most Markdown, but some constructs
are silently read differently, so the build cannot catch them:

* `$x$` and `$$x$$` are plain text; Verso maths is $`x` and $$`x`.
* `<https://...>` is plain text; write a link `[text](url)` or {url}`https://...`.
* a Markdown pipe table is a paragraph of text; write it inside a ```` ```table ```` code block.
* `**x**` is not bold: Verso's bold is `*x*`, and its emphasis is `_x_`.

With `--base REV`, it also reports each `*x*` that the file had at REV and still has: Markdown read
that as emphasis, while Verso reads it as bold, so a conversion should have changed it to `_x_`.

Usage: verso_docstrings.py [--base REV] FILE... (or NUL-separated paths on stdin with --stdin0).
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

VERSO_OPTION = re.compile(r"(?m)^set_option doc\.verso true\s*$")
DOC_START = re.compile(r"/--|/-!")
FENCE = re.compile(r"^(`{3,})")
CODE_SPAN = re.compile(r"(?P<tick>`+)(?:(?!(?P=tick)).)+?(?P=tick)")

CHECKS = [
    (re.compile(r"(?<![\\`$])\$(?![`$])(?=\S)[^$]*\S\$"),
     "TeX-style maths: write $`x` instead of $x$"),
    (re.compile(r"(?<![\\`])\$\$(?!`)"), "TeX-style display maths: write $$`x` instead of $$x$$"),
    (re.compile(r"<https?://[^>\s]*>"), "autolink: write [text](url) or {url}`https://...`"),
    (re.compile(r"(?<![\\*])\*\*(?=\S)"),
     "`**x**` is not bold in Verso: write *x* for bold, _x_ for emphasis"),
]
TABLE_ROW = re.compile(r"^\|.*\|$")
SINGLE_STAR = re.compile(r"(?<![\\*\w])\*(?=[^\s*])([^*\n]*?[^\s*\\])\*(?![*\w])")


def doc_lines(text: str):
    """Yield (line number, prose line with code spans removed, is table row allowed) for each
    docstring line that is outside a code block."""
    in_doc = False
    fence: str | None = None
    for number, line in enumerate(text.split("\n"), start=1):
        body = line
        if not in_doc:
            match = DOC_START.search(line)
            if not match:
                continue
            in_doc = True
            body = line[match.end():]
        stripped = body.strip()
        ends = fence is None and "-/" in body
        if ends:
            body = body[: body.index("-/")]
            stripped = body.strip()
        fence_match = FENCE.match(stripped)
        if fence is None and fence_match:
            fence = fence_match.group(1)
        elif fence is not None:
            if stripped.startswith(fence) and stripped.strip("`") == "":
                fence = None
        else:
            yield number, CODE_SPAN.sub("``", body)
        if ends:
            in_doc = False


def problems(text: str, base: str | None = None) -> list[tuple[int, str]]:
    if not VERSO_OPTION.search(text):
        return []
    out = []
    for number, prose in doc_lines(text):
        for pattern, message in CHECKS:
            if pattern.search(prose):
                out.append((number, message))
        if TABLE_ROW.match(prose.strip()):
            out.append((number, "Markdown table row: put the table in a ```table code block"))
    if base is not None:
        old = {m.group(0) for _, prose in doc_lines(base) for m in SINGLE_STAR.finditer(prose)}
        for number, prose in doc_lines(text):
            for m in SINGLE_STAR.finditer(prose):
                if m.group(0) in old:
                    out.append((number, f"{m.group(0)} was Markdown emphasis and is now bold: "
                                        f"write _{m.group(1)}_"))
    return sorted(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("files", nargs="*", type=Path)
    parser.add_argument("--stdin0", action="store_true", help="read NUL-separated paths from stdin")
    parser.add_argument("--base", help="a Git revision holding each file before conversion")
    args = parser.parse_args(argv)
    files = list(args.files)
    if args.stdin0:
        files += [Path(p) for p in sys.stdin.buffer.read().decode().split("\0") if p]
    status = 0
    for path in files:
        base = None
        if args.base:
            shown = subprocess.run(["git", "show", f"{args.base}:./{path}"], capture_output=True,
                                   text=True, cwd=Path.cwd())
            base = shown.stdout if shown.returncode == 0 else None
        for number, message in problems(path.read_text(encoding="utf-8"), base):
            print(f"{path}:{number}: {message}")
            status = 1
    return status


if __name__ == "__main__":
    raise SystemExit(main())
