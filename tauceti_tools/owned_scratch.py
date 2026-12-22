"""Temporary directories that name their creating process, and a sweep for those whose creator died.

A process killed with SIGKILL (`timeout -k`, a worker round's hard limit, an agent's command
timeout) runs no cleanup, so a scratch tree it made stays in the temporary directory. Each
directory made here records its owner in its own name, `<prefix><pidns>.<pid>.<start>-<random>`,
which `mkdtemp` creates atomically: there is no moment when a directory exists without its owner.
`sweep` removes this user's directories with known prefixes whose owner process is gone.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path

# Every scratch prefix the shared local checks and the script wrapper use.
PREFIXES = (
    "local-checks-",
    "local-dot-notation-",
    "local-guard-index-",
    "local-shims-",
    "tauceti-imports-",
    "tauceti-scripts-",
)
# A dead owner's directory is left alone this long after its last change, so a child the owner
# left behind (its supervisor killed only the owner) can finish with it first.
GRACE_SECONDS = 10 * 60


def _namespace() -> int:
    """This process's PID namespace inode, or 0 where there is none to read."""
    try:
        return int(re.fullmatch(r"pid:\[(\d+)\]", os.readlink("/proc/self/ns/pid")).group(1))
    except (OSError, AttributeError, ValueError):
        return 0


def _start_time(pid: int) -> int | None:
    """The process's start time in clock ticks since boot (Linux), 0 where unknown, None if it is gone."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            fields = handle.read().rsplit(b")", 1)[1].split()
        return int(fields[19])  # field 22 overall; the command name before ")" may contain spaces
    except FileNotFoundError:
        return None if os.path.isdir("/proc/self") else _exists(pid)
    except (OSError, IndexError, ValueError):
        return _exists(pid)


def _exists(pid: int) -> int | None:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except OSError:  # EPERM: alive, owned by someone else
        return 0
    return 0


def mkdtemp(prefix: str) -> Path:
    """`tempfile.mkdtemp(prefix=prefix)`, with this process recorded as the owner in the name."""
    pid = os.getpid()
    start = _start_time(pid) or 0
    return Path(tempfile.mkdtemp(prefix=f"{prefix}{_namespace()}.{pid}.{start}-"))


def _owner_alive(namespace: int, pid: int, start: int) -> bool:
    if namespace != _namespace():
        return True  # another PID namespace's process: its liveness cannot be checked from here
    current = _start_time(pid)
    if current is None:
        return False
    return not (start and current and current != start)  # a reused PID started at another time


def sweep(prefixes=PREFIXES, directory: str | None = None, grace: float = GRACE_SECONDS) -> list[Path]:
    """Remove this user's owned scratch directories whose owner is dead; return what was removed.

    Directories without an owner in their name (made before owners were recorded, or by
    another tool sharing a prefix) are never touched. Never raises: a sweep is best effort.
    """
    if os.name != "posix":  # os.kill(pid, 0) terminates the process on Windows
        return []
    removed = []
    root = Path(directory or tempfile.gettempdir())
    pattern = re.compile("(?:" + "|".join(map(re.escape, prefixes)) + r")(\d+)\.(\d+)\.(\d+)-[a-z0-9_]+")
    try:
        entries = list(os.scandir(root))
    except OSError:
        return removed
    now = time.time()
    for entry in entries:
        match = pattern.fullmatch(entry.name)
        if not match:
            continue
        try:
            info = entry.stat(follow_symlinks=False)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or now - info.st_mtime < grace:
                continue
            if _owner_alive(*map(int, match.groups())):
                continue
            path = root / entry.name
            remove_tree(path)
            removed.append(path)
        except OSError as error:
            print(f"tauceti-tools: could not remove stale scratch {entry.name}: {error}", file=sys.stderr)
    return removed


def remove_tree(path) -> None:
    """Remove a scratch tree, making unreadable or read-only entries writable when removal is refused."""
    retried = set()

    def retry(_function, name, error):
        if name in retried:
            raise error if isinstance(error, BaseException) else error[1]  # onexc, or onerror's exc_info
        retried.add(name)
        for target in (os.path.dirname(name), name):
            if target != name or not os.path.islink(name):  # never chmod through a symlink
                try:
                    os.chmod(target, 0o700)
                except OSError:
                    pass
        if os.path.isdir(name) and not os.path.islink(name):
            shutil.rmtree(name, **{_HANDLER: retry})
        elif os.path.lexists(name):
            os.unlink(name)

    shutil.rmtree(path, **{_HANDLER: retry})


_HANDLER = "onexc" if sys.version_info >= (3, 12) else "onerror"
