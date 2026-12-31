#!/usr/bin/env python3
"""Shared local content checks for Lake drivers and worker verification.

These checks use local Git state only. The full transitive/ownership audits remain in CI.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from tauceti_tools import owned_scratch
from tauceti_tools.assets.scripts import ci_git
from tauceti_tools.local_scope import LEAN_ROOT, POLICIES, deletions_only, git, local_main, scope, untracked

SCRIPTS = Path(__file__).resolve().parent


class Violation(ValueError):
    pass


# A worker or agent timeout ends a check with SIGTERM (or SIGHUP when its terminal goes away).
# Python's default for those signals exits without unwinding, which used to leave each
# extracted base tree (about 2 GB on TauCeti) behind in the temporary directory.
TERMINATING = tuple(getattr(signal, name) for name in ("SIGTERM", "SIGHUP", "SIGINT") if hasattr(signal, name))


class Terminated(BaseException):
    """Raised by the termination handler so every `scratch` directory is removed on the way out."""

    def __init__(self, number):
        super().__init__(number)
        self.number = number


def _terminate(number, _frame):
    # One unwind is enough: further signals must not interrupt the cleanup it runs.
    for other in TERMINATING:
        signal.signal(other, signal.SIG_IGN)
    raise Terminated(number)


def handle_termination():
    for number in TERMINATING:
        signal.signal(number, _terminate)


def _block_termination():
    if hasattr(signal, "pthread_sigmask"):
        return signal.pthread_sigmask(signal.SIG_BLOCK, TERMINATING)
    return None


def _restore_mask(mask):
    if mask is not None:
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)


def remove_tree(path):
    """Remove a scratch tree, making unreadable or read-only entries writable when removal is refused."""
    try:
        owned_scratch.remove_tree(path)
    except OSError as error:
        print(f"local-checks: could not remove {path}: {error}", file=sys.stderr)


@contextmanager
def scratch(prefix):
    """A fresh directory under TMPDIR (via `tempfile`), removed on every exit, including termination.

    SIGKILL cannot be handled, so the directory's name records this process as its owner and
    a later run's `owned_scratch.sweep` removes it once that owner is gone.

    Termination signals are held while the directory is created and while it is removed, so a
    signal can neither orphan it between `mkdtemp` and `try` nor cut its removal short; a signal
    held there is delivered as soon as the mask is restored.
    """
    path = None
    mask = _block_termination()
    try:
        path = owned_scratch.mkdtemp(prefix)
        _restore_mask(mask)
        yield path
    finally:
        try:
            _block_termination()
        finally:  # even when the signal lands before the mask takes effect
            try:
                if path is not None:
                    remove_tree(path)
            finally:
                _restore_mask(mask)


def extract_tree(root, commit, path, destination):
    """Extract `path` at `commit` into `destination`, streaming `git archive` into `tar` with no archive on disk."""
    # Git's stderr is inherited: an unread pipe could fill and stall the archive tar is waiting on.
    with subprocess.Popen(
        ["git", "--no-optional-locks", "-C", str(root), "archive", commit, path], stdout=subprocess.PIPE
    ) as archive:
        try:
            subprocess.run(["tar", "-xf", "-", "-C", str(destination)], stdin=archive.stdout, check=True)
            # tar may stop at the end-of-archive marker; drain the padding so git does not die of SIGPIPE.
            while archive.stdout.read(1 << 16):
                pass
        except BaseException:
            archive.kill()
            raise
        finally:
            archive.stdout.close()
    if archive.returncode:
        raise subprocess.CalledProcessError(archive.returncode, archive.args)


# Time a terminated check gets to run its own cleanup (lint-style.sh's trap) before it is killed.
GRACE_SECONDS = 30
_stopping = []


def execute(argv, env=None, check=True):
    """`subprocess.run`, except that a terminated run passes the signal on instead of SIGKILLing.

    `subprocess.run` SIGKILLs its child on any exception, which skips the child's own cleanup.
    Here the child gets the same signal and is left to finish while this process removes its
    scratch directories first (a supervisor may SIGKILL it soon); `reap_stopped` then waits.
    """
    process = subprocess.Popen(argv, env=env)
    try:
        code = process.wait()
    except BaseException as error:
        try:
            process.send_signal(error.number if isinstance(error, Terminated) else signal.SIGTERM)
        except (OSError, ValueError):
            pass
        _stopping.append(process)
        raise
    if check and code:
        raise subprocess.CalledProcessError(code, argv)
    return code


def reap_stopped(grace=GRACE_SECONDS):
    """Give checks stopped by a signal `grace` seconds to finish their cleanup, then kill them."""
    deadline = time.monotonic() + grace
    while _stopping:
        process = _stopping.pop()
        try:
            process.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def run(name, *args, env=None):
    command = [sys.executable] if name.endswith(".py") else ["bash", "-o", "pipefail"]
    execute([*command, str(SCRIPTS / name), *map(str, args)], env=env)


def sources(root, selected):
    # Use the same source inventory and header parser as CI. It rejects symlinks too.
    run("check-imports.py", "--root", root)
    directory = root / LEAN_ROOT.replace(".", "/")
    root_module = directory.with_suffix(".lean")
    run("check_source_options.py", directory, root_module)
    boundary = re.compile(r"(?m)^\s*(?:public\s+)?import\s+(?:TauCetiRoadmap|TauCetiReview)\b")
    for path in [root_module, *directory.rglob("*.lean")]:
        text = path.read_text()
        # The names are a cheap test that nearly every file fails; the pattern alone is slow.
        if ("TauCetiRoadmap" in text or "TauCetiReview" in text) and boundary.search(text):
            raise Violation(f"{path}: library sources must not import roadmap/review modules")
    diff_guards(root, selected)
    print("local-sources: PASS", flush=True)


def working_tree_commit(root):
    """A commit of the tree a push would carry: HEAD plus every tracked edit and untracked library file.

    It lives only in the object database. Untracked files outside the library are scratch,
    not PR content, so they are left out, as the local scope's untracked inventory does.
    """
    with scratch("local-guard-index-") as name:
        index = name / "index"
        current = Path(git(root, "rev-parse", "--path-format=absolute", "--git-path", "index").decode().strip())
        if current.is_file():
            shutil.copyfile(current, index)  # keeps the stat cache, so unchanged files are not rehashed
        env = dict(
            os.environ,
            GIT_INDEX_FILE=str(index),
            GIT_AUTHOR_NAME="lake lint",
            GIT_AUTHOR_EMAIL="lake-lint@localhost",
            GIT_COMMITTER_NAME="lake lint",
            GIT_COMMITTER_EMAIL="lake-lint@localhost",
        )

        def command(*args, stdin=None):
            return subprocess.run(
                ["git", "--no-optional-locks", "-C", str(root), *args],
                env=env,
                input=stdin,
                check=True,
                capture_output=True,
            ).stdout

        if not current.is_file():
            command("read-tree", "HEAD")
        command("add", "--update", "--", ".")
        library = LEAN_ROOT.replace(".", "/")
        extra = sorted(p for p in untracked(root) if p == library + ".lean" or p.startswith(library + "/"))
        if extra:
            command(
                "add",
                "--force",
                "--pathspec-from-file=-",
                "--pathspec-file-nul",
                stdin=b"".join(os.fsencode(p) + b"\0" for p in extra),
            )
        tree = command("write-tree").decode().strip()
        return command("commit-tree", tree, "-p", "HEAD", "-m", "lake lint working tree").decode().strip()


def diff_guards(root, selected):
    """PR CI's diff guards (review size, new-file length, scope) on the working tree.

    The same shared function as PR CI, queue admission and the staging member policy,
    measured from the same merge base as the rest of the local scope (`--base` overrides it).
    """
    head = working_tree_commit(root)
    with ci_git.repository_reader(root) as reader:
        result = ci_git.pr_guards(reader, selected["merge_base"], head, lean_root=LEAN_ROOT)
    print(
        f"diff size: +{result['additions']} / -{result['deletions']} across {result['files']} files"
        f" against {selected['merge_base']}",
        flush=True,
    )
    if result["violations"]:
        raise Violation("PR diff guards failed:\n" + "\n".join("  " + m for m in result["violations"]))


def dot_notation(root, selected, modules):
    """PR CI's dot-notation namespace lint, scoped to changed modules exactly as CI scopes it."""
    library = LEAN_ROOT.replace(".", "/")
    baseline = root / "scripts/lint-dot-notation-baseline.txt"  # the project's policy file wins
    if not baseline.is_file():
        baseline = SCRIPTS / "lint-dot-notation-baseline.txt"
    args = [
        "--baseline",
        baseline,
        "--mathlib-root",
        root / ".lake/packages/mathlib/Mathlib",
        "--source-root",
        root / library,
        "--context-cache",
        root / ".lake/dot-notation-context/context.json",
    ]
    if selected["mode"] == "scoped" or deletions_only(selected):
        merge = selected["merge_base"]
        # The lint reads base blobs without fetching. In a partial clone this diff, which needs both
        # versions of each changed file, makes Git fetch them first. It overlooks edits Git was told
        # to ignore (--assume-unchanged, --skip-worktree): the lint then checks every file.
        git(root, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--numstat", merge, "--", library)
        args += ["--only-modules", modules, "--base-source-git", root, "--base-source-commit", merge]
    run("lint-dot-notation.py", *args)


def shims(root, selected, policy):
    manifest = root / LEAN_ROOT.replace(".", "/") / "mathlib-shims.json"
    merge = selected["merge_base"]
    relative = manifest.relative_to(root).as_posix()
    try:
        baseline = git(root, "show", f"{merge}:{relative}")
    except subprocess.CalledProcessError:
        baseline = None
    if not manifest.exists() and baseline is None:
        return  # Checkouts before the shim registry have no obligations.
    with scratch("local-shims-") as directory:
        args = ["--repo-root", root, "--manifest", manifest, "--fail-on-available"]
        if baseline is not None:
            (directory / "mathlib-shims.json").write_bytes(baseline)
            extract_tree(root, merge, LEAN_ROOT.replace(".", "/"), directory)
            args += ["--base-manifest", directory / "mathlib-shims.json", "--base-root", directory]
            pins = git(
                root, "diff", "--no-ext-diff", "--name-only", merge, "--", "lake-manifest.json", "lean-toolchain"
            )
            if not pins and policy != "bump":
                args.append("--only-new")
                # Sources outside the diff are the merge base's, which passed the full scan, so only
                # changed ones are rescanned, as in PR CI. The list is one path per line; a path that
                # cannot be written that way keeps the full scan.
                changed = selected["changed"]
                if all(path.isprintable() for path in changed):
                    paths = directory / "changed-paths.txt"
                    paths.write_text("".join(path + "\n" for path in changed), encoding="utf-8")
                    args += ["--changed-paths", paths]
        run("check-expired-mathlib-shims.py", *args)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "phase",
        choices=(
            "verify",
            "test",
            "lint",
            "sources",
            "axioms",
            "module-system",
            "style",
            "dot-notation",
            "environment",
            "shim-expiry",
        ),
    )
    parser.add_argument("--base", default=os.environ.get("TAUCETI_VERIFY_BASE"))
    parser.add_argument(
        "--policy", choices=sorted(POLICIES), default=os.environ.get("TAUCETI_VERIFY_POLICY", "ordinary")
    )
    parser.add_argument("--modules", type=Path, help="Existing worker-selected module list")
    parser.add_argument("--lint-modules", type=Path, help="Additional defining modules named by CI lint findings")
    parser.add_argument(
        "--scoped",
        action="store_true",
        help="module-system only: audit just the --modules list, for a build that restored only those modules' outputs",
    )
    args = parser.parse_args(argv)
    if not os.environ.get(owned_scratch.SWEPT):
        owned_scratch.sweep()  # what killed runs (SIGKILL runs no cleanup) left behind
    root = Path(os.environ.get("TAUCETI_PROJECT_ROOT", ".")).resolve()
    os.chdir(root)
    # Ambient CI filters must not accidentally narrow the local contract.
    env = dict(os.environ)
    for key in ("AXIOMS_ONLY_MODULES", "LINT_ONLY_MODULES", "LINT_CHANGED_ONLY"):
        env.pop(key, None)
    env.update(TAUCETI_PROJECT_ROOT=str(root), TAUCETI_TRUSTED_SCRIPTS=str(SCRIPTS))
    if args.phase == "module-system":
        command = ["lake", "env", "lean", "--run", str(SCRIPTS / "ModuleSystem.lean")]
        if args.scoped:
            if not args.modules:
                raise ValueError("--scoped needs --modules")
            command += ["--modules", str(args.modules.resolve())]
        return execute(command, env=env, check=False)
    if args.scoped:
        raise ValueError("--scoped applies to the module-system phase only")
    selected = scope(root, args.base or local_main(root), args.policy)
    print(f"scope: {selected['mode']}: {selected['reason']}", flush=True)
    if selected["mode"] == "unknown":
        raise ValueError(f"cannot determine local check scope: {selected['reason']}")
    with scratch("local-checks-") as name:
        modules = name / "modules.txt"
        modules.write_text("".join(module + "\n" for module in selected["modules"]))
        if args.modules:
            modules = args.modules.resolve()
        lint_modules = modules
        if args.lint_modules:
            names = set(modules.read_text().splitlines()) | set(args.lint_modules.read_text().splitlines())
            lint_modules = name / "lint-modules.txt"
            lint_modules.write_text("".join(m + "\n" for m in sorted(names) if m))
        if args.phase in ("sources", "lint", "verify"):
            sources(root, selected)
        # These two read only the sources, so they run before the build: `verify` then reports a long
        # line without first building the library.
        if args.phase in ("style", "lint", "verify"):
            changed_only = "1" if selected["mode"] == "scoped" or deletions_only(selected) else "0"
            run("lint-style.sh", env={**env, "LINT_CHANGED_ONLY": changed_only, "LINT_ONLY_MODULES": str(lint_modules)})
        if args.phase in ("dot-notation", "lint", "verify"):
            dot_notation(root, selected, lint_modules)
        if args.phase == "verify":
            execute(["lake", "build", "--iofail"], env=env)
        if args.phase in ("shim-expiry", "lint", "verify"):
            shims(root, selected, args.policy)
        if args.phase in ("axioms", "test", "verify"):
            run("local_axioms.py", "--modules", modules, "--root", LEAN_ROOT, env=env)
        if args.phase in ("test", "verify"):
            execute(["lake", "env", "lean", "--run", str(SCRIPTS / "ModuleSystem.lean")], env=env)
        if args.phase in ("environment", "lint", "verify"):
            run("local_lint.py", "--modules", lint_modules, env=env)
    return 0


if __name__ == "__main__":
    handle_termination()
    try:
        raise SystemExit(main())
    except Terminated as stop:
        reap_stopped()
        raise SystemExit(128 + stop.number) from None
    except subprocess.CalledProcessError as error:
        raise SystemExit(error.returncode) from None
    except Violation as error:
        print(f"local-checks: {error}", file=sys.stderr)
        raise SystemExit(1) from None
    except (OSError, ValueError) as error:
        print(f"local-checks: {error}", file=sys.stderr)
        raise SystemExit(75) from None
