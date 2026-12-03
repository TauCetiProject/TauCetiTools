#!/usr/bin/env python3
"""Write the native output map of a build that stopped before Lake wrote its own.

    partial_outputs_map.py PROJECT OUTPUT

`lake build --rehash -o OUTPUT` writes the map (one `[input hash, "<archive hash>.ltar"]` line per
module) only when the build completes. A queue staging build that fails (`--fail-fast` stops at the
first broken module) has still built, and packed, every module that finished: Lake packs a module's
archive into `.lake/build/ir/<module>.ltar` (its hash in `<module>.ltar.hash`) and the artifact cache
as soon as the module is built, and its trace `.lake/build/lib/lean/<module>.trace` names the input
hash (`depHash`), the map's key. This script pairs them into the same map, so `lake cache stage` can
stage what the failed build made for the unaudited scope (pr-build.yml, sandbox-build.sh `partial`).

A module is listed only when all of these hold, so a pair never joins an archive to another build's
trace:

* its trace parses and names a 16-hex-digit `depHash`;
* `<module>.ltar` and `<module>.ltar.hash` are regular files, the hash file names 16 hex digits, and
  the archive is no older than the trace (Lake removes both when it rebuilds a module and packs the
  archive after writing the trace, so an archive older than its trace is not this trace's);
* the artifact cache holds a regular `<hash>.ltar`.

The archives' bytes are then checked against their names by lake_output_check.py, which reads this
map, before anything is staged. The header is the schema version line of a revision map Lake
downloaded into this cache (written by the same toolchain), else `DEFAULT_HEADER`. Runs inside the
build sandbox, reads only the project's `.lake` and executes nothing. Prints the number of modules.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from pathlib import Path

NAME = re.compile(r"[0-9a-f]{16}")
DEFAULT_HEADER = '"2026-03-17"'  # Lake's CacheMap.schemaVersion in v4.37.0-rc1


def regular(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    return info if stat.S_ISREG(info.st_mode) else None


def cache_dir(project: Path) -> Path:
    configured = os.environ.get("LAKE_CACHE_DIR")
    return Path(configured) if configured else project / ".lake/cache"


def header(cache: Path) -> str:
    """The schema version line of a revision map in the cache, if one parses as a date string."""
    revisions = cache / "revisions"
    try:
        maps = sorted(revisions.glob("*/*.jsonl"))
    except OSError:
        maps = []
    for path in maps:
        if regular(path) is None:
            continue
        try:
            with path.open() as handle:
                line = handle.readline().strip()
        except OSError:
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return json.dumps(value)
    return DEFAULT_HEADER


def rows(project: Path) -> list[tuple[str, str]]:
    lib = project / ".lake/build/lib/lean"
    ir = project / ".lake/build/ir"
    artifacts = cache_dir(project) / "artifacts"
    found: dict[str, str] = {}
    if not lib.is_dir() or lib.is_symlink():
        return []
    for directory, _, files in os.walk(lib):
        for file in sorted(files):
            if not file.endswith(".trace"):
                continue
            trace = Path(directory) / file
            trace_info = regular(trace)
            if trace_info is None:
                continue
            stem = trace.relative_to(lib).with_suffix("")
            try:
                value = json.loads(trace.read_text())
            except (OSError, ValueError):
                continue
            dep_hash = value.get("depHash") if isinstance(value, dict) else None
            if not isinstance(dep_hash, str) or not NAME.fullmatch(dep_hash):
                continue
            archive = ir / (str(stem) + ".ltar")
            hash_file = ir / (str(stem) + ".ltar.hash")
            archive_info = regular(archive)
            if archive_info is None or regular(hash_file) is None:
                continue
            if archive_info.st_mtime_ns < trace_info.st_mtime_ns:
                continue
            try:
                name = hash_file.read_text().strip().strip('"')
            except OSError:
                continue
            if not NAME.fullmatch(name) or regular(artifacts / f"{name}.ltar") is None:
                continue
            found.setdefault(dep_hash, f"{name}.ltar")
    return sorted(found.items())


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: partial_outputs_map.py PROJECT OUTPUT", file=sys.stderr)
        return 2
    project, output = Path(argv[0]), Path(argv[1])
    entries = rows(project)
    lines = [header(cache_dir(project))] + [json.dumps([key, name], separators=(",", ":")) for key, name in entries]
    temporary = output.with_name(output.name + ".tmp")
    temporary.write_text("\n".join(lines) + "\n")
    os.replace(temporary, output)
    print(len(entries))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
