"""Read the changed Lean headers in GitHub's test merges without checking out PR code."""

import errno
import os
import re
import subprocess
import tempfile
import time
from contextlib import contextmanager

import import_index
from lean_source import strip_comments_and_strings

# Project templates rewrite the canonical, mixed-case repository name. This
# allowlist stays fixed even in scripts materialized for another project.
REPO = "taucetiproject/tauceti"
REMOTE = f"https://github.com/{REPO}.git"
# Bound each sweep independently of the size of the backlog. Fetch trees and then
# just the changed sources in bounded batches, with no REST request per open PR.
WINDOW = 128
MAX_FILES = 32
MAX_BLOBS = 512
PACK_BLOBS = 128
# Seven splits suffice to isolate one bad blob in a full pack. Share this
# allowance across the sweep, even when every request fails.
MAX_SPLITS = (PACK_BLOBS - 1).bit_length()
MAX_PACK_BYTES = 32 * 1024 * 1024
MAX_BYTES = 256 * 1024
GIT_ERRORS = (subprocess.CalledProcessError, subprocess.TimeoutExpired)
# The lexer retains «» around masked identifiers. Consume the entire import
# so a quoted component doesn't hide the next simple import.
IMPORT = re.compile(
    r"(?:(?:public|private|meta)\s+)*import(?:\s+|(?=«))(?:all(?:\s+|(?=«)))?"
    r"((?:[^\s«»]|«[^»]*»)+)(?=\s|$)"
)


def imports(source):
    """Recognise only simple imports in the header, as in queue admission."""
    text = strip_comments_and_strings(source).lstrip()
    for keyword in ("module", "prelude"):
        if text.startswith(keyword) and text[len(keyword):len(keyword) + 1].isspace():
            text = text[len(keyword):].lstrip()
    pos = 0
    while pos < len(text):
        match = IMPORT.match(text, pos)
        if not match:
            break
        pos = match.end()
        while pos < len(text) and text[pos].isspace():
            pos += 1
        name = match[1]
        if len(name) <= 240 and re.fullmatch(r"TauCeti(?:\.[\w']+)+", name):
            yield name


def window(rows, run):
    ordered = sorted(rows, key=lambda row: row["number"])
    if not ordered:
        return ordered
    # Rotate first pick within each window too. Otherwise the same large PRs
    # could exhaust the blob budget on every visit to a short or busy window.
    cycle, slot = divmod(run, (len(ordered) + WINDOW - 1) // WINDOW)
    start = slot * WINDOW
    group = ordered[start:start + WINDOW]
    first = cycle % len(group)
    return group[first:] + group[:first]


def changed_sources(git, row):
    """Insist on the exact pair we observed. GitHub regenerates merge refs lazily."""
    ref = f"refs/check/{row['number']}"
    parents = git("rev-list", "-1", "--parents", ref).decode().split()
    if parents[1:] != [row["base_oid"], row["head_oid"]]:
        return []
    raw = git("diff-tree", "-r", "--no-renames", "--no-abbrev", "-z",
              row["base_oid"], ref, "--", "TauCeti", "TauCeti.lean")
    fields = iter(raw.split(b"\0")[:-1])
    sources = []
    for entry, path in zip(fields, fields, strict=True):
        _, mode, _, oid, _ = entry.split()
        if mode not in (b"100644", b"100755") or not path.endswith(b".lean"):
            continue
        # Paths may appear in a public Markdown notice.
        source = path.decode(errors="replace")
        if len(path) > 512 or not re.fullmatch(r"TauCeti(?:/[\w'.-]+)*\.lean", source):
            continue
        sources.append((source, oid.decode()))
        if len(sources) > MAX_FILES:
            return []
    return sources


def present(git, tree, paths):
    entries = git("ls-tree", "-z", tree, "--", *paths).split(b"\0")
    return {entry.split(b"\t", 1)[1].decode() for entry in entries if entry.startswith(b"100")}


def find_gaps(git, row, sources, headers):
    imported = {}
    for path, oid in sources:
        for name in headers.get(oid, ()):
            imported.setdefault(name.replace(".", "/") + ".lean", (path, name))
    # The PR provided it, main removed it, and the actual merge still lacks it.
    # This excludes typos, a PR's own new modules, and compatibility shims.
    paths = sorted(imported)
    findings = []
    for start in range(0, len(paths), 64):
        group = paths[start:start + 64]
        missing = present(git, row["head_oid"], group) - present(git, row["base_oid"], group)
        if missing:
            missing -= present(git, f"refs/check/{row['number']}", sorted(missing))
        findings.extend(imported[p] for p in sorted(missing))
        if len(findings) >= 5:
            break
    return findings[:5]


def limit_pack():
    """Bound the fetch subprocess's pack file on the Linux sweep runner."""
    import resource

    # An oversized pack can terminate index-pack with SIGXFSZ. Don't leave
    # a core file in the disposable repository.
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    _, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    if hard == resource.RLIM_INFINITY or hard > MAX_PACK_BYTES:
        resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_PACK_BYTES, MAX_PACK_BYTES))


def fetch_headers(git, fetch, blobs, splits=None):
    if splits is None:
        splits = iter(range(MAX_SPLITS))
    headers = {}
    pending = [blobs[start:start + PACK_BLOBS] for start in range(0, len(blobs), PACK_BLOBS)]
    while pending:
        group = pending.pop(0)
        try:
            git(*fetch, "--no-filter", "--refetch", "--stdin", "origin",
                data="".join(oid + "\n" for oid in group).encode())
        except GIT_ERRORS as exc:
            if isinstance(exc, subprocess.CalledProcessError) and len(group) > 1 and next(splits, None) is not None:
                middle = len(group) // 2
                pending.extend((group[:middle], group[middle:]))
            else:
                print(f"Skipping unavailable import scan pack ({len(group)} files)", flush=True)
            continue
        for oid in group:
            try:
                if int(git("cat-file", "-s", oid)) <= MAX_BYTES:
                    headers[oid] = tuple(imports(git("cat-file", "blob", oid).decode(errors="replace")))
            except GIT_ERRORS:
                print(f"Skipping unreadable import scan blob {oid}", flush=True)
    return headers


def source_batches(git, rows):
    """Keep each PR together and check a full batch before fetching the next."""
    seen = set()
    batch, blobs = [], []
    for row in rows:
        try:
            sources = changed_sources(git, row)
        except GIT_ERRORS:
            print(f"Skipping unavailable diff for PR #{row['number']}", flush=True)
            continue
        new = dict.fromkeys(oid for _, oid in sources if oid not in seen)
        if not sources or len(seen) + len(new) > MAX_BLOBS:
            continue
        seen.update(new)
        batch.append((row, sources))
        blobs.extend(new)
        if len(blobs) + MAX_FILES > PACK_BLOBS:
            yield batch, blobs
            batch, blobs = [], []
    if batch:
        yield batch, blobs


def scan_rows(git, fetch, rows):
    findings, headers = {}, {}
    completed = []
    splits = iter(range(MAX_SPLITS))
    try:
        for batch, blobs in source_batches(git, rows):
            headers.update(fetch_headers(git, fetch, blobs, splits))
            for row, sources in batch:
                try:
                    gaps = find_gaps(git, row, sources, headers)
                except GIT_ERRORS:
                    print(f"Skipping unavailable trees for PR #{row['number']}", flush=True)
                    continue
                if gaps:
                    findings[row["number"]] = gaps
                if os.getenv("STALE_IMPORT_INDEX") and all(oid in headers for _, oid in sources):
                    completed.append((row, import_index.fingerprints(sources, headers)))
    except TimeoutError:
        print("Import scan time budget exhausted; keeping completed checks", flush=True)
    import_index.record(completed)
    return findings


@contextmanager
def temporary_repo():
    """Allow a late Git write between removing the last file and its directory."""
    directory = tempfile.TemporaryDirectory()
    try:
        yield directory.name
    finally:
        for attempt in range(3):
            try:
                # TemporaryDirectory also handles read-only Git packs on Windows.
                directory.cleanup()
                break
            except OSError as exc:
                if exc.errno != errno.ENOTEMPTY or attempt == 2:
                    raise
                time.sleep(0.1)


def scan(rows, remote=REMOTE):
    """Use a disposable bare repo and a fixed public remote. Never pass the App token to Git."""
    if not rows:
        return {}
    with temporary_repo() as root:
        deadline = time.monotonic() + 180
        env = {"PATH": os.environ["PATH"], "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1",
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}

        def git(*args, data=None):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("import scan time budget exhausted")
            limit = limit_pack if os.name == "posix" and args[0] == "fetch" else None
            return subprocess.run(["git", *args], cwd=root, env=env, input=data, capture_output=True, preexec_fn=limit,
                                  timeout=min(remaining, 90), check=True).stdout

        git("init", "--bare", "--template=")
        git("remote", "add", "origin", remote)
        git("config", "fetch.unpackLimit", "1")  # Keep a pack, so RLIMIT_FSIZE bounds the batch.
        fetch = ("fetch", "--no-auto-maintenance", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules")
        # A PR closed since the listing may have lost its merge ref. Request only
        # advertised objects so that one absent ref cannot starve the whole window.
        refs = {f"refs/pull/{int(r['number'])}/merge": r for r in rows}
        advertised = git("ls-remote", "--refs", "origin", *refs).decode().splitlines()
        objects = {ref: oid for oid, ref in (line.split("\t") for line in advertised)}
        rows = [row for ref, row in refs.items() if ref in objects]
        specs = [f"{objects[ref]}:refs/check/{r['number']}" for ref, r in refs.items() if ref in objects]
        if not specs:
            return {}
        git(*fetch, "--depth=2", "--filter=blob:none", "origin", *specs)
        return scan_rows(git, fetch, rows)
