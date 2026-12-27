#!/usr/bin/env python3
"""Audit headers: reject missing project sources, meta imports and direct implementation imports.

No Lake environment or compiled artifacts are used. ImportHeaders.lean uses the
pinned Lean and Lake header parsers and reads candidate sources only as data. External
imports, elaboration, and all existing build/audit gates remain Lake's responsibility.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess


def inventory(root: Path) -> list[dict]:
    """Fail closed on unreadable, absent, or symlinked source inventory."""
    if not (root / "TauCeti").is_dir() or (root / "TauCeti").is_symlink():
        raise ValueError("missing or symlinked TauCeti source directory")
    names = ["TauCeti.lean"]
    for directory, dirs, files in os.walk(root / "TauCeti", onerror=_raise):
        for name in dirs + files:
            path = Path(directory) / name
            if path.is_symlink():
                raise ValueError(f"symlinked source path: {path}")
        names.extend((Path(directory) / name).relative_to(root).as_posix()
                     for name in files if name.endswith(".lean"))
    sources = []
    for name in sorted(names):
        path = root / name
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"missing or symlinked source: {name}")
        # JSON preserves whitespace/escapes in paths; components preserve quoted Lean names.
        sources.append({"file": str(path), "components": list(Path(name[:-5]).parts)})
    return sources


def threads() -> int:
    """LEAN_NUM_THREADS, else the cores this process may use, at most 16 (lint-env.sh's cap).

    `lean --run` does not read the variable itself: its task pool takes every core unless told.
    """
    value = os.environ.get("LEAN_NUM_THREADS", "").strip()
    if value.isascii() and value.isdigit() and int(value) > 0:
        return int(value)
    try:
        cores = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):  # macOS has no such call; a sandbox may refuse it
        cores = os.cpu_count() or 1
    return min(cores, 16)


def _raise(error: OSError) -> None:
    raise error


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--lean", default="lean")
    parser.add_argument("--driver", type=Path,
                        default=Path(__file__).resolve().with_name("ImportHeaders.lean"))
    args = parser.parse_args(argv)
    root = args.root.resolve()
    try:
        sources = inventory(root)
    except ValueError as error:  # A symlinked or missing source is the candidate's own problem.
        print(f"check-imports: {error}")
        return 1
    except OSError as error:
        print(f"check-imports: {error}")
        return 2
    try:
        result = subprocess.run([args.lean, f"--threads={threads()}", "--run",
                                 str(args.driver.resolve())],
                                input=json.dumps(sources), capture_output=True,
                                text=True, check=False,
                                env={**os.environ, "LEAN_ABORT_ON_PANIC": "1"})
        if result.returncode:
            raise ValueError(f"Lean header driver exited {result.returncode}: "
                             f"{result.stderr.strip() or result.stdout.strip()}")
        report = json.loads(result.stdout)
        if not isinstance(report, dict) or report.get("checked") != len(sources):
            raise ValueError("header driver did not check the complete source inventory")
        problems = report.get("problems")
        if not isinstance(problems, list):
            raise ValueError("header driver did not report a list of problems")
        paths = {source["file"]: str(Path(source["file"]).relative_to(root))
                 for source in sources}
        for problem in problems:
            if (not isinstance(problem, dict) or problem.get("file") not in paths
                    or not isinstance(problem.get("message"), str)):
                raise ValueError("malformed problem from header driver")
        for problem in problems:
            name = paths[problem["file"]].replace("\r", "\\r").replace("\n", "\\n")
            message = problem["message"].replace("\r", "\\r").replace("\n", "\\n")
            # Plain text keeps candidate-controlled names out of workflow command syntax.
            print(f"{name}: {message}")
        if problems:
            print(f"check-imports: {len(problems)} problem(s); compilation refused")
            return 1
        print(f"check-imports: all local imports exist and no forbidden imports in {len(sources)} "
              "exact-candidate source(s)")
        return 0
    except (OSError, ValueError, TypeError) as error:
        print(f"check-imports: {error}")
        return 2  # The check did not complete; 1 is reserved for header problems.


if __name__ == "__main__":
    raise SystemExit(main())
