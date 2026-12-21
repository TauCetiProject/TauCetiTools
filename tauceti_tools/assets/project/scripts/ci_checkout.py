#!/usr/bin/env python3
"""Fetch complete immutable CI histories once, then materialize private checkouts.

Identity resolution remains ci_git.py's separate fail-closed operation. This
source store is fresh, unfiltered, job-owned, and outside every candidate tree.
Only its objects directory is exposed read-only to candidate sandboxes.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import os
import random
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

if __package__:
    from .ci_git import (
        Git, cli_source_arguments, cli_source_repositories, github_url, repository_from_record,
        repository_record, sha, source_urls,
    )
else:
    from ci_git import (
        Git, cli_source_arguments, cli_source_repositories, github_url, repository_from_record,
        repository_record, sha, source_urls,
    )

STORE = ".ci-source.git"
ROLES = {"head": "pr", "base": "base", "mergebase": "mergebase"}
FETCH_TIMEOUT = 600
FETCH_ATTEMPTS = 3
# Checkout options shared by materialize and widen. Sparse checkouts use literal,
# root-anchored non-cone patterns, so a listed path names exactly that file or
# directory and nothing else.
SPARSE_OPTIONS = ("-c", "core.bare=false", "-c", "submodule.recurse=false",
                  "-c", "core.sparseCheckout=true", "-c", "core.sparseCheckoutCone=false")


def workspace_path(value):
    path = Path(value).resolve(strict=True)
    if not path.is_dir() or any(c in str(path) for c in "\n\r\0"):
        raise ValueError("expected an ordinary workspace directory")
    return path


class SourceGit(Git):
    """Keep local Git limits; source transfers have their own process lifetime."""

    def __init__(self, *args, fetch_timeout=FETCH_TIMEOUT, **kwargs):
        if fetch_timeout <= 0:
            raise ValueError("fetch timeout must be positive")
        super().__init__(*args, **kwargs)
        self.fetch_timeout = fetch_timeout
        token = kwargs.get("token")
        self.redactions = (token, base64.b64encode(f"x-access-token:{token}".encode()).decode()) if token else ()

    def transfer(self, url, references):
        command = self.command + [
            "fetch",
            # The store lives for one job. Detached automatic repacking can
            # remove packs while the following fsck or offline readers use them.
            "--no-auto-maintenance",
            "--no-tags",
            "--no-recurse-submodules",
            url,
            *(f"+{source}:{target}" for source, target in references),
        ]
        # A timeout must stop git-remote-https/index-pack as well as their parent
        # before retrying against this same store. Credentials remain in env only.
        process = subprocess.Popen(
            command, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True
        )
        try:
            output, error = process.communicate(timeout=self.fetch_timeout)
        except subprocess.TimeoutExpired:
            output, error = self.stop_transfer(process)
            raise subprocess.TimeoutExpired(command, self.fetch_timeout, output=output, stderr=error) from None
        except BaseException:
            self.stop_transfer(process)
            raise
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, command, output, error)

    @staticmethod
    def stop_transfer(process):
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            return process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            return process.communicate()

    def fetch_sources(self, url, references, *, attempts=FETCH_ATTEMPTS):
        if attempts < 1:
            raise ValueError("fetch attempts must be positive")
        # Match actions/checkout v4's three tries and 10–20 second jitter. Retain
        # verified packs between attempts; never change the requested identities.
        for attempt in range(1, attempts + 1):
            print(f"CI source fetch: attempt {attempt}/{attempts}", file=sys.stderr, flush=True)
            try:
                self.transfer(url, references)
                return
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
                diagnostic = (error.stderr or b"").decode(errors="replace")
                for secret in self.redactions:
                    diagnostic = diagnostic.replace(secret, "[redacted]")
                # Escape newlines/control characters, including workflow command
                # syntax, rather than replaying remote text as runner commands.
                print("CI source fetch failed: " + json.dumps(diagnostic[-4096:]), file=sys.stderr, flush=True)
                if attempt == attempts:
                    # The workflow reports only an exhausted transfer as a retryable Git fetch failure.
                    error.transfer_exhausted = True
                    raise
                time.sleep(random.randint(10, 20))


def fetch_sources(
    repository,
    head_repository,
    head,
    base,
    mergebase,
    workspace,
    *,
    token=None,
    credential_origin=None,
    fetch_timeout=FETCH_TIMEOUT,
    attempts=FETCH_ATTEMPTS,
):
    upstream, candidate, forge = source_urls(
        repository, head_repository, token=token, credential_origin=credential_origin, legacy_url=github_url
    )
    head, base, mergebase = map(sha, (head, base, mergebase))
    workspace = workspace_path(workspace)
    store = workspace / STORE
    # Reserve only a new path. An existing or dangling-symlink store belongs to
    # someone else and must never be reinitialized or removed on failure.
    store.mkdir()
    started = time.monotonic()
    try:
        with tempfile.TemporaryDirectory(prefix="ci-source-home-") as home:
            git = SourceGit(store, home, token=token, token_origin=forge,
                            follow_redirects=forge is None, fetch_timeout=fetch_timeout)
            if upstream.lower() == candidate.lower():
                git.fetch_sources(upstream, [(base, "refs/ci/base"), (head, "refs/ci/head")], attempts=attempts)
            else:
                git.fetch_sources(upstream, [(base, "refs/ci/base")], attempts=attempts)
                git.fetch_sources(candidate, [(head, "refs/ci/head")], attempts=attempts)
            for value in (head, base, mergebase):
                git.commit(value)
            actual = git.run("merge-base", "--all", base, head).stdout.decode().splitlines()
            if actual != [mergebase]:
                raise ValueError("source history differs from the resolved merge base")
            if (store / "shallow").exists() or list((store / "objects/pack").glob("*.promisor")):
                raise ValueError("source store must contain complete unfiltered history")
            # Complete-history validation has a separate generous deadline too;
            # it must not inherit the identity resolver's short local limit.
            subprocess.run(
                git.command + ["fsck", "--connectivity-only", "--no-dangling", "--no-reflogs", head, base],
                env=git.env,
                check=True,
                capture_output=True,
                timeout=FETCH_TIMEOUT,
            )
            identity = dict(
                schema=2 if forge is not None else 1,
                repository=repository_record(repository) if forge is not None else repository,
                head_repository=repository_record(head_repository) if forge is not None else head_repository,
                head=head,
                base=base,
                mergebase=mergebase,
            )
            (store / "identity.json").write_text(json.dumps(identity) + "\n")
        return dict(
            store=str(store),
            seconds=round(time.monotonic() - started, 3),
            pack_bytes=sum(p.stat().st_size for p in (store / "objects/pack").glob("*.pack")),
        )
    except BaseException:
        # Preserve the original failure if cleanup itself fails. This directory
        # was reserved by us and remains owned by normal job cleanup.
        with contextlib.suppress(OSError):
            shutil.rmtree(store)
        raise


def sparse_patterns(paths):
    """Root-anchored literal patterns for exact repository-relative paths.

    Every wildmatch special character is escaped, so a pattern can only match
    the path it was made from (and, for a directory, everything below it).
    """
    patterns = []
    for path in paths:
        parts = path.split("/") if isinstance(path, str) else []
        if (
            not parts
            or any(part in ("", ".", "..") or part.lower() == ".git" for part in parts)
            or any(ord(c) < 32 or ord(c) == 127 for c in path)
        ):
            raise ValueError(f"sparse checkout path must be a plain repository-relative path: {path!r}")
        escaped = "".join("\\" + c if c in "\\*?[]!#" else c for c in path)
        if escaped.endswith(" "):
            escaped = escaped[:-1] + "\\ "
        patterns.append("/" + escaped)
    return patterns


def materialize(workspace, role, commit, paths=None):
    """Check out one fetched identity; with paths, only those files and directories."""
    workspace, commit = workspace_path(workspace), sha(commit)
    if role not in ROLES:
        raise ValueError("unknown checkout role")
    patterns = None if paths is None else sparse_patterns(paths)
    if patterns is not None and not patterns:
        raise ValueError("a sparse checkout needs at least one path")
    store = workspace / STORE
    identity_file = store / "identity.json"
    if store.is_symlink() or not stat.S_ISREG(identity_file.lstat().st_mode) or identity_file.stat().st_size > 4096:
        raise ValueError("missing ordinary source identity")
    identity = json.loads(identity_file.read_text())
    if (
        not isinstance(identity, dict)
        or type(identity.get("schema")) is not int
        or identity["schema"] not in (1, 2)
        or identity.get(role) != commit
    ):
        raise ValueError("checkout differs from the fetched immutable identity")
    if identity["schema"] == 2:
        repository = repository_from_record(identity["repository"])
        head_repository = repository_from_record(identity["head_repository"])
        upstream, candidate, _forge = source_urls(repository, head_repository)
    else:
        upstream = github_url(identity["repository"])
        candidate = github_url(identity["head_repository"])
    objects = store / "objects"
    if objects.is_symlink() or not objects.is_dir():
        raise ValueError("missing ordinary source objects")
    destination = workspace / ROLES[role]
    if destination.exists() or destination.is_symlink():
        raise ValueError("checkout destination must be new")
    started = time.monotonic()
    with (
        tempfile.TemporaryDirectory(prefix=f".ci-checkout-{role}-", dir=workspace) as temporary,
        tempfile.TemporaryDirectory(prefix="ci-checkout-home-") as home,
    ):
        stage = Path(temporary)
        # A clean metadata repository never loads the candidate's hooks/config.
        # Its alternate points to a stable path, surviving pr -> pr-raw-head.
        git = Git(stage / ".git", home)
        (stage / ".git/objects/info/alternates").write_text(str(objects) + "\n")
        git.commit(commit)
        options = ["-c", "core.bare=false", "-c", "submodule.recurse=false"]
        if patterns is not None:
            # Written before the first checkout, so files outside the listed
            # paths are never created; the index still records the whole tree.
            (stage / ".git/info").mkdir()
            (stage / ".git/info/sparse-checkout").write_text("".join(p + "\n" for p in patterns))
            options = list(SPARSE_OPTIONS)
        git.run(*options, f"--work-tree={stage}", "checkout", "--quiet", "--force", "--detach", commit)
        git.run("config", "core.bare", "false")
        if patterns is not None:
            git.run("config", "core.sparseCheckout", "true")
            git.run("config", "core.sparseCheckoutCone", "false")
        git.run("remote", "add", "origin", candidate if role == "head" else upstream)
        if git.run("rev-parse", "HEAD").stdout.decode().strip() != commit:
            raise ValueError("materialized head differs from its immutable identity")
        stage.rename(destination)
    result = dict(role=role, commit=commit, seconds=round(time.monotonic() - started, 3))
    if patterns is not None:
        result["paths"] = list(paths)
    return result


def widen(workspace, role, paths, fallback=None):
    """Add exact paths to a sparse checkout made by materialize.

    The checkout's metadata repository is the clean one materialize wrote; the
    added files come from the same immutable commit already checked out. With
    a fallback, a path that is not plain (such as one with `.` or empty parts,
    which readers may normalise) adds the whole fallback path instead, a
    superset of anything such a path could name below it.
    """
    workspace = workspace_path(workspace)
    if role not in ROLES:
        raise ValueError("unknown checkout role")
    if fallback is not None:
        sparse_patterns([fallback])
        plain = []
        for path in paths:
            try:
                sparse_patterns([path])
            except ValueError:
                path = fallback
            if path not in plain:
                plain.append(path)
        paths = plain
    patterns = sparse_patterns(paths)
    checkout = workspace / ROLES[role]
    metadata = checkout / ".git"
    sparse = metadata / "info/sparse-checkout"
    if (
        checkout.is_symlink() or not checkout.is_dir()
        or metadata.is_symlink() or not metadata.is_dir()
        or sparse.is_symlink() or not sparse.is_file()
    ):
        raise ValueError("widen needs a sparse checkout made by materialize")
    if not patterns:
        return dict(role=role, added=[])
    started = time.monotonic()
    git = shutil.which("git")
    if git is None:
        raise OSError("Git is unavailable")
    with tempfile.TemporaryDirectory(prefix="ci-checkout-home-") as home:
        env = {
            "PATH": os.defpath, "HOME": home, "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1",
        }
        command = [git, "--no-replace-objects", f"--git-dir={metadata}", f"--work-tree={checkout}",
                   "-c", "core.hooksPath=/dev/null", "-c", "core.attributesFile=/dev/null", *SPARSE_OPTIONS]
        before = subprocess.run(command + ["rev-parse", "HEAD"], env=env, check=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120).stdout
        with sparse.open("a") as stream:
            stream.write("".join(p + "\n" for p in patterns))
        # Classic sparse update: apply the extended patterns to the index's tree.
        subprocess.run(command + ["read-tree", "-mu", "HEAD"], env=env, check=True,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        after = subprocess.run(command + ["rev-parse", "HEAD"], env=env, check=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120).stdout
        if before != after:
            raise ValueError("widened checkout moved off its immutable identity")
    return dict(role=role, added=list(paths), seconds=round(time.monotonic() - started, 3))


def main():
    # Detached transfer groups must receive cancellation before GitHub escalates
    # from SIGINT/SIGTERM to killing the action's original process group.
    def cancel(signum, _frame):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, cancel)
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    fetch = actions.add_parser("fetch")
    fetch.add_argument("--repository", required=True)
    fetch.add_argument("--head-repository", required=True)
    fetch.add_argument("--head", required=True)
    fetch.add_argument("--base", required=True)
    fetch.add_argument("--mergebase", required=True)
    fetch.add_argument("--workspace", default=".")
    fetch.add_argument("--fetch-timeout", type=float, default=FETCH_TIMEOUT)
    fetch.add_argument("--github-env", type=Path)
    cli_source_arguments(fetch)
    checkout = actions.add_parser("materialize")
    checkout.add_argument("--workspace", default=".")
    checkout.add_argument("--role", choices=ROLES, required=True)
    checkout.add_argument("--commit", required=True)
    checkout.add_argument("--path", dest="paths", action="append", default=None,
                          help="check out only this repository-relative file or directory (repeatable)")
    more = actions.add_parser("widen")
    more.add_argument("--workspace", default=".")
    more.add_argument("--role", choices=ROLES, required=True)
    more.add_argument("--path", dest="paths", action="append", default=[],
                      help="add this repository-relative file or directory (repeatable)")
    more.add_argument("--fallback", help="add this path instead of any --path that is not plain")
    args = vars(parser.parse_args())
    action = args.pop("action")
    environment = None
    try:
        if action == "fetch":
            environment = args.pop("github_env")
            source_kind = args.pop("source_kind")
            repository, head_repository, credential = cli_source_repositories(
                args["repository"], args["head_repository"], source_kind=source_kind,
                source_origin=args.pop("source_origin"), credential_origin=args.pop("credential_origin"),
            )
            args.update(repository=repository, head_repository=head_repository)
            token = os.environ.get("CI_SOURCE_GIT_TOKEN" if source_kind is not None else "CI_GIT_TOKEN")
            result = fetch_sources(**args, token=token, credential_origin=credential)
            if environment is not None:
                # Let the workflow exec Python directly, so runner cancellation
                # reaches this process rather than a command-substitution shell.
                with environment.open("a") as stream:
                    stream.write("CI_SOURCE_OBJECTS=" + result["store"] + "/objects\n")
        elif action == "widen":
            result = widen(**args)
        else:
            result = materialize(**args)
        print(json.dumps(result, sort_keys=True))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        # Do not print the credential-bearing environment. The workflow keeps
        # resolved H/B for its existing always-run checkout-failure reporting.
        print(f"::error::CI source checkout failed: {error}", file=sys.stderr)
        if action == "fetch" and environment is not None and getattr(error, "transfer_exhausted", False):
            # Every attempt of a transfer failed: infrastructure, which PR CI reports for CI
            # recovery to retry once. Validation and local failures stay ordinary failures.
            with contextlib.suppress(OSError), environment.open("a") as stream:
                stream.write("SOURCE_TRANSFER_FAILED=1\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
