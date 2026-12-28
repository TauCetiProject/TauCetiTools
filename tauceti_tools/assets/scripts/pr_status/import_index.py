"""Untrusted scheduling hints only. Recheck all findings against the live merge."""

import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

MAX_BYTES = 8 * 1024 * 1024
MAX_IMPORTS = 64
PRIORITY = 32
MAX_CURSOR_GAP = 8  # Bound retries of an old cache when Actions cannot persist new entries.


def digest(path):
    return hashlib.sha256(path.encode()).hexdigest()[:16]


def _read(name):
    if not name:
        return {}
    try:
        path = Path(name)
        if path.is_file() and not path.is_symlink():
            with path.open("rb") as f:
                data = f.read(MAX_BYTES + 1)
            if len(data) <= MAX_BYTES:
                obj = json.loads(data)
                if isinstance(obj, dict):
                    return obj
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def _load():
    entries = {}
    data = _read(os.getenv("STALE_IMPORT_INDEX"))
    cursor = data.pop("_cursor", None)
    if not (isinstance(cursor, list) and len(cursor) == 2
            and all(type(n) is int and 0 <= n < 2**63 for n in cursor)):
        cursor = None
    for key, entry in data.items():
        if not (re.fullmatch(r"[1-9][0-9]{0,11}", key) and isinstance(entry, list) and len(entry) == 3):
            continue
        oid, paths, pending = entry
        if (isinstance(oid, str) and re.fullmatch("[0-9a-f]{40}", oid)
                and isinstance(paths, list) and len(paths) <= MAX_IMPORTS
                and all(isinstance(p, str) and re.fullmatch("[0-9a-f]{16}", p) for p in paths)
                and isinstance(pending, bool)):
            entries[key] = entry
    return entries, cursor


def _save(entries, cursor):
    path = Path(os.environ["STALE_IMPORT_INDEX"])
    try:
        payload = entries if cursor is None else {**entries, "_cursor": cursor}
        data = json.dumps(payload, separators=(",", ":")).encode()
        if len(data) > MAX_BYTES or path.is_symlink():
            return False
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
            try:
                f.write(data)
                f.close()
                os.replace(f.name, path)
            finally:
                Path(f.name).unlink(missing_ok=True)
        return True
    except OSError:
        print("Import index unavailable; retaining rotating checks", flush=True)
        return False


def _removed(repo):
    token = os.getenv("STALE_IMPORT_READ_TOKEN")
    if not token or os.getenv("GITHUB_EVENT_NAME") != "push":
        return set()
    event = _read(os.getenv("GITHUB_EVENT_PATH"))
    if event.get("ref") != "refs/heads/main":
        return set()
    before, after = event.get("before"), event.get("after")
    if not all(isinstance(s, str) and re.fullmatch("[0-9a-f]{40}", s) and s != "0" * 40 for s in (before, after)):
        return set()
    # Actions omits the per-commit path lists. Use just the first comparison
    # page (up to 300 files); the rotating pass covers omissions and outages.
    try:
        result = subprocess.run(
            ["gh", "api", f"repos/{repo}/compare/{before}...{after}?per_page=1",
             "--jq", '[.files[] | if .status == "removed" then .filename elif .status == "renamed" then .previous_filename else empty end]'],
            env={**os.environ, "GH_TOKEN": token}, capture_output=True, check=True, timeout=15)
        paths = json.loads(result.stdout)
        if isinstance(paths, list):
            return {digest(p) for p in paths if isinstance(p, str) and re.fullmatch(r"TauCeti/[\w'/]+\.lean", p)}
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        print("Import change list unavailable; retaining rotating checks", flush=True)
    return set()


def select(rows, run, *, opened=None):
    """Track all open heads, but schedule only live candidates."""
    import stale_imports

    rows = list(rows)
    if not os.getenv("STALE_IMPORT_INDEX"):
        return stale_imports.window(rows, run)
    cache, cursor = _load()
    if cursor and not 0 <= run - cursor[0] <= MAX_CURSOR_GAP:
        cursor = None
    # Cancelled pending workflows consume run numbers, but never visit a window.
    # Seed from the run number on a cold cache and replay the same slot on retry.
    slot = run if cursor is None else cursor[1] + int(cursor[0] != run)
    regular = stale_imports.window(rows, slot)
    removed = _removed(stale_imports.REPO) if cache else set()
    entries = {}
    # A base push can temporarily leave otherwise eligible heads UNKNOWN.
    for row in rows if opened is None else opened:
        key = str(row["number"])
        entry = cache.get(key)
        if entry and entry[0] == row.get("head_oid"):
            if not removed.isdisjoint(entry[1]):
                entry[2] = True
            entries[key] = entry
    if not _save(entries, [run, slot] if rows else cursor):
        return stale_imports.window(rows, run)
    pending = []
    for row in rows:
        entry = entries.get(str(row["number"]))
        if entry and entry[0] == row.get("head_oid") and entry[2]:
            pending.append(row)
    if not pending:
        return regular
    pending.sort(key=lambda r: r["number"])
    offset = slot % len(pending)
    urgent = (pending[offset:] + pending[:offset])[:min(PRIORITY, stale_imports.WINDOW // 4)]
    # Reserve early blob budget for the regular front row even in a flood of removals.
    order = urgent[:1] + regular[:1] + urgent[1:] + regular[1:]
    return list({r["number"]: r for r in order}.values())[:stale_imports.WINDOW]


def record(completed):
    """Only update after a complete header read and successful live tree checks."""
    if not os.getenv("STALE_IMPORT_INDEX") or not completed:
        return
    entries, cursor = _load()
    for row, paths in completed:
        entries[str(row["number"])] = [row["head_oid"], paths, False]
    _save(entries, cursor)


def fingerprints(sources, headers):
    paths = {}
    for _, oid in sources:
        for name in headers[oid]:
            paths[name] = None
            if len(paths) == MAX_IMPORTS:
                break
        if len(paths) == MAX_IMPORTS:
            break
    return [digest(name.replace(".", "/") + ".lean") for name in paths]
