"""Temporary directories that name their creating process, and a sweep for those whose creator died.

A process killed with SIGKILL (`timeout -k`, a worker round's hard limit, an agent's command
timeout) runs no cleanup, so a scratch tree it made stays in the temporary directory. Each
directory made here records its owner in its own name,
`<prefix><pidns>.<pid>.<start>.<pgid>-<random>`, which `mkdtemp` creates atomically: there is no
moment when a directory exists without its owner. `sweep` removes this user's directories with
known prefixes once their owner is gone, and with it every process in its process group
(or that group has left the tree untouched for hours).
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
# An orphaned directory is left alone this long after its last top-level change, a margin for
# processes outside the owner's group that were handed its path.
GRACE_SECONDS = 10 * 60
# A dead owner's process group keeps its directories only this long: a long-lived group (a
# worker loop that runs many checks) must not keep a killed check's tree forever.
GROUP_SECONDS = 6 * 60 * 60
# Set by the script wrapper once it has swept, so the script it runs need not scan again.
SWEPT = "TAUCETI_SCRATCH_SWEPT"


def _procfs() -> bool:
    """Whether /proc describes this process's own PID namespace (a namespaced process may see its parent's)."""
    try:
        return os.readlink("/proc/self") == str(os.getpid())
    except OSError:
        return False


def _namespace() -> int:
    """This process's PID namespace inode, or 0 where there is none to read."""
    try:
        return int(re.fullmatch(r"pid:\[(\d+)\]", os.readlink("/proc/self/ns/pid")).group(1))
    except (OSError, AttributeError, ValueError):
        return 0


def _start_time(pid: int) -> int | None:
    """Start time in clock ticks since boot from a trusted /proc, 0 if unreadable, None if the process is gone."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            fields = handle.read().rsplit(b")", 1)[1].split()
        return int(fields[19])  # field 22 overall; the command name before ")" may contain spaces
    except FileNotFoundError:
        return None
    except (OSError, IndexError, ValueError):
        return 0


def mkdtemp(prefix: str) -> Path:
    """`tempfile.mkdtemp(prefix=prefix)`, with this process recorded as the owner in the name."""
    pid = os.getpid()
    owner = "0.0.0.0"  # unknown: never swept
    if os.name == "posix":
        start = _start_time(pid) if _procfs() else 0
        owner = f"{_namespace()}.{pid}.{start or 0}.{os.getpgid(0)}"
    return Path(tempfile.mkdtemp(prefix=f"{prefix}{owner}-"))


def _signalable(send, target: int) -> bool:
    """Whether `send(target, 0)` finds a process (or group); anything but a clear "no such" counts as yes."""
    try:
        send(target, 0)
    except ProcessLookupError:
        return False
    except (OSError, OverflowError, ValueError):
        return True
    return True


def _orphaned(namespace: int, pid: int, start: int, group: int, idle: float) -> bool:
    """Whether the directory's owner is gone, and so is its process group unless the tree has long been idle."""
    if not pid or namespace != _namespace():
        return False  # unknown, or another PID namespace's process: its liveness cannot be checked here
    if _signalable(os.killpg, group) and idle < GROUP_SECONDS:
        return False  # a child the owner started, killed without it, may still use the directory
    if _signalable(os.kill, pid):
        current = _start_time(pid) if _procfs() else 0
        if current is not None and not (start and current and current != start):
            return False  # alive, or a PID whose reuse cannot be told apart
    return True


def _sweepable_root(info: os.stat_result) -> bool:
    """A root where no other user can swap an entry between its checks and its removal."""
    return bool(info.st_mode & stat.S_ISVTX) or (info.st_uid == os.getuid() and not info.st_mode & 0o022)


def sweep(prefixes=PREFIXES, directory: str | None = None, grace: float = GRACE_SECONDS) -> list[Path]:
    """Remove this user's owned scratch directories whose owner is dead; return what was removed.

    Directories without an owner in their name (made before owners were recorded, or by
    another tool sharing a prefix) are never touched. Never raises: a sweep is best effort.
    """
    removed: list[Path] = []
    # os.kill(pid, 0) is no liveness probe on Windows, and a /proc of another namespace misleads.
    if os.name != "posix" or (os.path.isdir("/proc/self") and not _procfs()):
        return removed
    try:
        root = Path(directory or tempfile.gettempdir())
        if not _sweepable_root(os.stat(root)):
            return removed
        pattern = re.compile("(?:" + "|".join(map(re.escape, prefixes)) + r")(\d+)\.(\d+)\.(\d+)\.(\d+)-[a-z0-9_]+")
        with os.scandir(root) as scan:
            entries = [entry for entry in scan if pattern.fullmatch(entry.name)]
    except (OSError, ValueError):
        return removed
    now = time.time()
    for entry in entries:
        try:
            info = entry.stat(follow_symlinks=False)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or now - info.st_mtime < grace:
                continue
            if not _orphaned(*map(int, pattern.fullmatch(entry.name).groups()), now - info.st_mtime):
                continue
            path = root / entry.name
            remove_tree(path)
            removed.append(path)
        except FileNotFoundError:
            continue  # a concurrent sweep removed it first
        except OSError as error:
            print(f"tauceti-tools: could not remove stale scratch {entry.name}: {error}", file=sys.stderr)
    return removed


def remove_tree(path) -> None:
    """Remove a scratch tree, making unreadable or read-only entries writable when removal is refused.

    Only entries inside the tree are ever made writable, never the directory that holds it.
    """
    top = os.path.abspath(path)
    retried = set()

    def retry(_function, name, error):
        exception = error if isinstance(error, BaseException) else error[1]  # onexc, or onerror's exc_info
        if isinstance(exception, FileNotFoundError):
            return  # already gone
        if name in retried:
            raise exception
        retried.add(name)
        for target in (os.path.dirname(name), name):
            absolute = os.path.abspath(target)
            inside = absolute == top or absolute.startswith(top + os.sep)
            if inside and (target != name or not os.path.islink(name)):  # never chmod through a symlink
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
