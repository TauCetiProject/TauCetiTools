#!/usr/bin/env python3
"""Resolve CI identities over Git and read immutable metadata without GitHub REST.

The repository/ref authority remains with the trusted workflow and bors validator.
Network reads use a fresh bare repository; local reads borrow only object databases,
never candidate configuration, refs, attributes, hooks, or executable helpers.
"""
from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import json
import os
from pathlib import Path
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time


PINS = ("lake-manifest.json", "lean-toolchain")
GIT_TIMEOUT = 120
# An identity fetch carries every commit of the base branch (about 160 MiB of
# commits in TauCeti at the end of 2026, growing with history). That takes seconds
# on a well-connected host, but minutes on a contributed host with a slower link
# to GitHub, and an attempt stopped at its deadline restarts from nothing. Give
# each attempt the same ten minutes as ci_checkout.py's source fetch, and retry a
# failed or stalled transfer like actions/checkout does: three tries with 10-20
# seconds of jitter.
FETCH_TIMEOUT = 600
FETCH_ATTEMPTS = 3
# `resolve` exits with this code (EX_TEMPFAIL) only when a fetch failed or ran
# past its deadline on every attempt, so the workflow can report infrastructure
# rather than a verdict. A rejected identity (a moved head, a diverged staging
# ref, no single merge base) or a local Git failure still exits 1.
TRANSIENT_EXIT = 75


def sha(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value) or value == "0" * 40:
        raise ValueError("expected an immutable commit SHA")
    return value


def github_url(repository):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ValueError("expected a GitHub owner/repository")
    if any(part in (".", "..") for part in repository.split("/")):
        raise ValueError("invalid GitHub repository")
    return f"https://github.com/{repository}.git"


def source_urls(repository, head_repository, *, token=None, credential_origin=None, legacy_url=None):
    """Resolve explicit source identities before any Git or credential use.

    Legacy strings retain their fixed GitHub meaning. Qualified identities never
    inherit GitHub credentials, and a supplied credential must independently name
    its trusted origin; request-controlled repository metadata cannot move it.
    """
    if isinstance(repository, str) and isinstance(head_repository, str):
        if credential_origin is not None:
            from tauceti_tools.forge import GITHUB
            if credential_origin != GITHUB:
                raise ValueError("legacy source credentials must belong to GitHub")
        url = legacy_url or github_url
        return url(repository), url(head_repository), None
    from tauceti_tools.forge import Forge, RepositoryRef
    if not isinstance(repository, RepositoryRef) or not isinstance(head_repository, RepositoryRef):
        raise ValueError("source and head repositories require the same explicit identity format")
    if not isinstance(repository.forge, Forge) or not isinstance(head_repository.forge, Forge):
        raise ValueError("source repositories require validated forge origins")
    if repository.forge != head_repository.forge:
        raise ValueError("candidate and base repositories must belong to the same source forge")
    if credential_origin is not None and (
        not isinstance(credential_origin, Forge) or credential_origin != repository.forge
    ):
        raise ValueError("source credential belongs to a different forge origin")
    if token and credential_origin is None:
        raise ValueError("qualified source credentials require an independently configured origin")
    return repository.url + ".git", head_repository.url + ".git", repository.forge


def repository_record(repository):
    return {"forge": {"kind": repository.forge.kind, "url": repository.forge.url}, "name": repository.name}


def repository_from_record(value):
    from tauceti_tools.forge import Forge, RepositoryRef
    if not isinstance(value, dict) or set(value) != {"forge", "name"}:
        raise ValueError("invalid qualified source repository record")
    forge = value["forge"]
    if (not isinstance(forge, dict) or set(forge) != {"kind", "url"}
            or not isinstance(forge["kind"], str) or not isinstance(forge["url"], str)):
        raise ValueError("invalid source forge record")
    return RepositoryRef(Forge(forge["kind"], forge["url"]), value["name"])


def cli_source_arguments(parser):
    parser.add_argument("--source-kind", choices=("github", "forgejo"))
    parser.add_argument("--source-origin")
    parser.add_argument("--credential-origin")


def cli_source_repositories(repository, head_repository, *, source_kind, source_origin, credential_origin):
    if source_kind is None and source_origin is None and credential_origin is None:
        return repository, head_repository, None
    if source_kind is None or source_origin is None:
        raise ValueError("qualified sources require both source kind and origin")
    from tauceti_tools.forge import Forge, RepositoryRef
    forge = Forge(source_kind, source_origin)
    credential = Forge(source_kind, credential_origin) if credential_origin is not None else None
    return RepositoryRef(forge, repository), RepositoryRef(forge, head_repository), credential


class Git:
    def __init__(self, repository, home, *, objects=None, token=None, token_origin=None, follow_redirects=True):
        self.executable = shutil.which("git")
        if not self.executable:
            raise OSError("Git is unavailable")
        self.repository = Path(repository)
        self.env = {
            "PATH": os.defpath, "HOME": str(home), "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1",
        }
        # Credentials stay in this clean child's environment, scoped to one
        # canonical origin. Neither arguments nor persistent config carry them.
        if token:
            origin = "https://github.com"
            if token_origin is not None:
                from tauceti_tools.forge import Forge
                if not isinstance(token_origin, Forge):
                    raise ValueError("Git credential origin requires a qualified forge")
                origin = token_origin.url
            encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            self.env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=f"http.{origin}/.extraheader",
                            GIT_CONFIG_VALUE_0=f"AUTHORIZATION: basic {encoded}")
        subprocess.run([self.executable, "init", "--quiet", "--bare", "--template=", str(self.repository)],
                       env=self.env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if objects is not None:
            self.env["GIT_OBJECT_DIRECTORY"] = str(objects)
        self.command = [self.executable, "--no-replace-objects", f"--git-dir={self.repository}",
                        "-c", "core.hooksPath=/dev/null", "-c", "core.attributesFile=/dev/null",
                        "-c", "credential.helper=", "-c", "fetch.fsckObjects=true"]
        if not follow_redirects:
            self.command += ["-c", "http.followRedirects=false"]

    def run(self, *args, check=True, input=None):
        return subprocess.run(self.command + list(args), env=self.env, check=check, input=input,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=GIT_TIMEOUT)

    def branch(self, value):
        # Branches must be full ordinary branch names, never revisions, refspecs,
        # options, HEAD, tags, or object paths. check-ref-format handles edge cases.
        if not value or value.startswith("-") or value == "HEAD":
            raise ValueError("expected a branch name")
        ref = "refs/heads/" + value
        if self.run("check-ref-format", ref, check=False).returncode:
            raise ValueError("invalid branch name")
        return ref

    def fetch(self, url, references, *, attempts=FETCH_ATTEMPTS):
        """Fetch the named refs, retrying a failed or stalled transfer.

        Each attempt requests the same refspecs into the same refs; callers read
        and verify the refs only after one attempt succeeds, so a retry never
        changes which identities are checked.
        """
        if attempts < 1:
            raise ValueError("fetch attempts must be positive")
        command = self.command + ["fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--filter=tree:0",
                                  url, *(f"+{source}:{destination}" for source, destination in references)]
        for attempt in range(1, attempts + 1):
            try:
                return run_process_group(command, self.env, FETCH_TIMEOUT)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
                if attempt == attempts:
                    # Only an exhausted transfer is retryable infrastructure (TRANSIENT_EXIT).
                    error.transfer_exhausted = True
                    raise
                # Never replay remote stderr: it could contain credentials.
                reason = (f"exceeded its {FETCH_TIMEOUT}-second deadline" if isinstance(error, subprocess.TimeoutExpired)
                          else f"exited {error.returncode}")
                print(f"ci-git: fetch attempt {attempt}/{attempts} {reason}; retrying", file=sys.stderr, flush=True)
                time.sleep(random.randint(10, 20))

    def commit(self, value):
        sha(value)
        if self.run("cat-file", "-t", value).stdout != b"commit\n":
            raise ValueError("identity endpoint is not a commit")
        return value


def resolve(repository, head_repository, head, base_ref, store, *, staging_ref=None, token=None, credential_origin=None):
    """Capture B once and compute the exact merge base, failing closed on missing history.

    A staging ref must already have been selected by the bors authority. It must
    point to H, and B must be a strict ancestor of H (GitHub compare status=ahead).
    Without staging_ref, base_ref names an ordinary branch, or an immutable base
    SHA supplied by a trusted merge-group event. No candidate content is executed.
    """
    upstream, candidate, forge = source_urls(
        repository, head_repository, token=token, credential_origin=credential_origin, legacy_url=github_url
    )
    sha(head)
    store = Path(store)
    if store.exists():
        raise ValueError("identity object store must be new")
    with tempfile.TemporaryDirectory(prefix="ci-git-home-") as home:
        git = Git(store, home, token=token, token_origin=forge, follow_redirects=forge is None)
        base_source = base_ref if re.fullmatch(r"[0-9a-f]{40}", base_ref) else git.branch(base_ref)
        if len(base_source) == 40:
            sha(base_source)
        head_source = git.branch(staging_ref) if staging_ref is not None else head
        if staging_ref is not None and upstream.lower() != candidate.lower():
            raise ValueError("staging candidate must be in the upstream repository")
        base_destination, head_destination = "refs/ci/base", "refs/ci/head"
        if upstream.lower() == candidate.lower():
            git.fetch(upstream, [(base_source, base_destination), (head_source, head_destination)])
        else:
            git.fetch(upstream, [(base_source, base_destination)])
            git.fetch(candidate, [(head_source, head_destination)])
        base = git.commit(git.run("rev-parse", base_destination).stdout.decode().strip())
        actual_head = git.commit(git.run("rev-parse", head_destination).stdout.decode().strip())
        if actual_head != head:
            raise ValueError("candidate ref differs from this dispatch")
        if staging_ref is not None:
            ancestry = git.run("merge-base", "--is-ancestor", base, head, check=False)
            if base == head or ancestry.returncode != 0:
                raise ValueError("bors base is not a strict ancestor of its staging commit")
        mergebase = git.run("merge-base", "--all", base, head).stdout.decode().splitlines()
        if len(mergebase) != 1:
            raise ValueError("expected one exact merge base")
        return {"base_sha": base, "mergebase": git.commit(mergebase[0]),
                "staging_sha": actual_head if staging_ref is not None else ""}


def run_process_group(command, env, timeout):
    """Run a network Git command; on its deadline, stop git-remote-https and index-pack too."""
    process = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               start_new_session=True)
    try:
        output, error = process.communicate(timeout=timeout)
    except BaseException as interrupted:
        output, error = stop_process_group(process)
        if isinstance(interrupted, subprocess.TimeoutExpired):
            raise subprocess.TimeoutExpired(command, timeout, output=output, stderr=error) from None
        raise
    if process.returncode:
        raise subprocess.CalledProcessError(process.returncode, command, output, error)
    return subprocess.CompletedProcess(command, 0, output, error)


def stop_process_group(process):
    """SIGTERM first, so Git's handlers remove its ref and shallow lock files before a retry."""
    for stop, grace in ((signal.SIGTERM, 5), (signal.SIGKILL, None)):
        try:
            os.killpg(process.pid, stop)
        except ProcessLookupError:
            pass
        try:
            return process.communicate(timeout=grace)
        except subprocess.TimeoutExpired:
            continue


@contextmanager
def object_reader(checkout):
    objects = (Path(checkout) / ".git/objects").resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="ci-git-read-") as directory:
        yield Git(Path(directory) / "repo.git", directory, objects=objects)


@contextmanager
def repository_reader(repository):
    """Read the object database of a local repository, worktree or bare clone.

    Only the object directory is borrowed, as in `object_reader`; the repository's
    configuration, attributes and hooks never reach the diff.
    """
    objects = subprocess.run(
        ["git", "-C", str(repository), "rev-parse", "--path-format=absolute", "--git-path", "objects"],
        check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=GIT_TIMEOUT,
    ).stdout.decode().strip()
    with tempfile.TemporaryDirectory(prefix="ci-git-read-") as directory:
        yield Git(Path(directory) / "repo.git", directory, objects=Path(objects).resolve(strict=True))


def tree_entry(checkout, commit, path):
    """Return mode/type/OID for a pin, including symlinks so the caller rejects them."""
    sha(commit)
    if path not in PINS:
        raise ValueError("expected a Lake pin path")
    with object_reader(checkout) as git:
        git.commit(commit)
        result = git.run("ls-tree", "-z", commit, "--", path).stdout
        if not result:
            return ""
        fields = result.split(b"\0")
        if len(fields) != 2 or fields[-1] or b"\t" not in fields[0]:
            raise ValueError("malformed tree entry")
        metadata, name = fields[0].split(b"\t", 1)
        if name != path.encode():
            raise ValueError("unexpected tree path")
        mode, kind, oid = metadata.decode().split(" ")
        sha(oid)
        return f"{mode} {kind} {oid}"


def lint_metadata(checkout, base, head):
    """Read the exact merge base and batch commit titles without a REST compare.

    Read the complete immutable batch, including every source citation. Batch
    size alone must not select full-library lint. PR scope only needs the merge base.
    """
    with object_reader(checkout) as git:
        git.commit(base)
        git.commit(head)
        bases = git.run("merge-base", "--all", base, head).stdout.decode().splitlines()
        if len(bases) != 1:
            raise ValueError("expected one exact merge base")
        history = f"{base}..{head}"
        count = int(git.run("rev-list", "--count", history).stdout)
        messages = git.run("log", "--no-show-signature", "--format=%B", "-z",
                           history).stdout.decode(errors="replace").split("\0")
        if messages[-1] or len(messages) - 1 != count:
            raise ValueError("malformed local commit metadata")
        # %s folds a multiline first paragraph; policy uses the exact first line.
        # Keep explicit source citations separately so a qualified native PR
        # cannot disappear when this compact metadata drops the body.
        commits = []
        for message in messages[:-1]:
            row = {"commit": {"message": message.split("\n", 1)[0]}}
            citations = re.findall(r"^Source-PR:[ \t]*(.*)$", message, re.M)
            if citations:
                row["source_prs"] = citations
            commits.append(row)
        return {"merge_base_commit": {"sha": git.commit(bases[0])},
                "total_commits": count,
                "commits": commits}


# Per-PR review caps. PR CI and the staging candidate's retained-member policy
# both apply them through `review_size`, so the two checks cannot disagree.
REVIEW_ADDED_LINE_CAP = 3000
REVIEW_REMOVED_LINE_CAP = 2000
REVIEW_FILE_CAP = 2000
NEW_FILE_LINE_CAP = 1250


def _diff_records(raw, stat_field):
    """Split `git diff -z` output into (stat, paths) records.

    With `-z`, an ordinary record is `stat<path>\0` and a rename is
    `stat\0<old>\0<new>\0`, where stat ends in a tab for --numstat and in NUL
    for --name-status. `stat_field` parses the leading field into (stat, path),
    returning an empty path when the two-path rename form follows.
    """
    fields = raw.split(b"\0")
    if fields.pop() != b"":
        raise ValueError("malformed Git diff output")
    records = []
    index = 0
    while index < len(fields):
        stat, name, index = stat_field(fields, index)
        if name:
            records.append((stat, (name,)))
            continue
        if index + 2 > len(fields) or not fields[index] or not fields[index + 1]:
            raise ValueError("truncated Git rename record")
        records.append((stat, (fields[index], fields[index + 1])))
        index += 2
    return records


def _numstat_field(fields, index):
    parts = fields[index].split(b"\t", 2)
    if len(parts) != 3:
        raise ValueError("malformed Git line statistics")
    return (parts[0], parts[1]), parts[2], index + 1


def _status_field(fields, index):
    if index + 1 >= len(fields):
        raise ValueError("truncated Git status record")
    status = fields[index]
    # Copies and renames carry two paths; every other status carries one.
    if status[:1] in (b"R", b"C"):
        return status, b"", index + 1
    return status, fields[index + 1], index + 2


def review_size(git, base, head, *, large_refactor=False):
    """Measure one PR's review size between exact commits from local objects.

    Use the merge base as `base`, as GitHub does for a PR. Renames are detected
    at Git's default similarity, so a moved file is one changed file whose lines
    are only its edits, and its destination is not a new file. Binary files
    count as changed files with zero lines, as on GitHub. Unreadable statistics
    raise ValueError so that every caller fails closed. `large_refactor` is the caller's
    verdict from `large_refactor_approved`: it lifts the file and line caps, never the
    new-file cap.
    """
    git.commit(base)
    git.commit(head)
    diff = ("diff", "--no-ext-diff", "--no-textconv", "--find-renames", "-z")
    numstat = _diff_records(git.run(*diff, "--numstat", base, head, "--").stdout, _numstat_field)
    additions = deletions = 0
    added_lines = {}
    pins = {name.encode() for name in PINS}
    pins_changed = False
    for (adds, dels), names in numstat:
        if adds == dels == b"-":
            adds = dels = b"0"
        if not (adds.isdigit() and dels.isdigit()):
            raise ValueError("unreadable Git line statistics")
        additions += int(adds)
        deletions += int(dels)
        added_lines[names[-1]] = int(adds)
        pins_changed = pins_changed or bool(pins.intersection(names))
    statuses = _diff_records(
        git.run(*diff, "--name-status", "--diff-filter=A", base, head, "--").stdout, _status_field
    )
    new_lean_files = []
    for status, names in statuses:
        if status != b"A" or len(names) != 1 or names[0] not in added_lines:
            raise ValueError("inconsistent Git added-file listing")
        if names[0].endswith(b".lean"):
            new_lean_files.append((os.fsdecode(names[0]), added_lines[names[0]]))
    lines_capped = additions > REVIEW_ADDED_LINE_CAP or deletions > REVIEW_REMOVED_LINE_CAP
    return {
        "additions": additions,
        "deletions": deletions,
        "files": len(numstat),
        "pins_changed": pins_changed,
        "large_refactor": bool(large_refactor),
        "new_lean_files": sorted(new_lean_files),
        # A Lake-pin bump's diff is forced upstream, so only the file cap applies.
        # An admin-approved large refactor skips all three caps.
        "too_large": not large_refactor
        and (len(numstat) > REVIEW_FILE_CAP or (lines_capped and not pins_changed)),
        "new_files_too_long": sorted(
            (name, lines) for name, lines in new_lean_files if lines > NEW_FILE_LINE_CAP
        ),
    }


# A repository admin's `large-refactor` label lifts the three review-size caps for one PR,
# for a mechanical change that cannot sensibly be split. Every caller of `pr_guards` asks
# `large_refactor_approved` with its own GitHub read credential.
LARGE_REFACTOR_LABEL = "large-refactor"


def _github_time(value):
    import datetime as dt

    return dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc).timestamp()


def large_refactor_approved(read, repo, number, labels, committed_at):
    """Whether PR `number` of the GitHub repository `repo` is an admin-approved large refactor.

    `read(path)` returns parsed JSON for a GitHub REST GET; `labels` are the PR's current label
    names; `committed_at` is the head commit's committer time (Unix seconds, from local objects).
    It holds when the label is present, its latest `labeled` event is by a user who is a
    repository admin now, that event is later than the head's committer time and no force push
    followed it. So removing the label ends the exemption, and a push after labelling ends it
    too unless the pushed commit claims an older committer time. Unreadable evidence raises.
    """
    if LARGE_REFACTOR_LABEL not in {str(name).lower() for name in labels}:
        return False
    events, page = [], 1
    while True:
        rows = read(f"repos/{repo}/issues/{int(number)}/events?per_page=100&page={page}")
        if not isinstance(rows, list):
            raise ValueError("unreadable PR events")
        events += rows
        if len(rows) < 100:
            break
        page += 1
    labelled = [e for e in events if e.get("event") == "labeled"
                and str((e.get("label") or {}).get("name", "")).lower() == LARGE_REFACTOR_LABEL]
    if not labelled:
        return False
    latest = max(labelled, key=lambda e: e["id"])
    if any(e.get("event") == "head_ref_force_pushed" and e["id"] > latest["id"] for e in events):
        return False
    if _github_time(latest["created_at"]) <= committed_at:
        return False
    actor = latest.get("actor") or {}
    login, actor_id = actor.get("login"), actor.get("id")
    if not isinstance(login, str) or not login or type(actor_id) is not int:
        return False
    from urllib.parse import quote

    permission = read(f"repos/{repo}/collaborators/{quote(login, safe='')}/permission")
    if not isinstance(permission, dict):
        raise ValueError("unreadable collaborator permission")
    return (permission.get("role_name") or permission.get("permission")) == "admin" and (
        permission.get("user") or {}).get("id") == actor_id


def large_refactor_head(read, repo, number, git, head):
    """`large_refactor_approved` for a PR whose current head must be exactly `head`."""
    pull = read(f"repos/{repo}/pulls/{int(number)}")
    if not isinstance(pull, dict) or not isinstance(pull.get("labels"), list):
        raise ValueError("unreadable pull request")
    if (pull.get("head") or {}).get("sha") != head:
        return False
    labels = [label.get("name", "") for label in pull["labels"] if isinstance(label, dict)]
    return large_refactor_approved(read, repo, number, labels, committer_time(git, head))


def committer_time(git, commit):
    """A commit's committer time in Unix seconds, from local objects."""
    return int(git.run("show", "-s", "--format=%ct", git.commit(commit)).stdout.decode().strip())


# Root files a PR may change without a human merge, beside the library directory and its
# root module. Lakefiles are deliberately absent. The queue's admission allow-list is
# TauCetiReview `default_allow_files`; the two must agree.
SCOPE_ROOT_FILES = ("lake-manifest.json", "lean-toolchain", "docbuild/docs/references.bib")


def out_of_scope(paths, lean_root="TauCeti"):
    """Changed paths outside the library and the allowed root files, which need a human merge."""
    directory = lean_root.replace(".", "/")
    allowed = {directory + ".lean", *SCOPE_ROOT_FILES}
    return sorted({p for p in paths if not (p.startswith(directory + "/") or p in allowed)})


def changed_paths(git, base, head):
    """Every path a diff touches, both sides of a rename included."""
    git.commit(base)
    git.commit(head)
    raw = git.run("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z",
                  base, head, "--").stdout
    fields = raw.split(b"\0")
    if fields.pop() != b"":
        raise ValueError("malformed Git name listing")
    return [os.fsdecode(name) for name in fields]


# Every landed file must be reviewable as text in a plain diff. An added or modified file
# must be UTF-8 without NUL bytes or other control characters (tab, line feed, carriage
# return and form feed aside), must not be a Git LFS pointer or a submodule (gitlink),
# and a `.gitattributes` must not mark files binary or attach a diff, merge or filter
# driver, which would hide their content from diff-based review. Exact paths listed here
# may carry non-text content; the list is empty by design, and extending it is a
# reviewed TauCetiTools change.
TEXT_CONTENT_ALLOWLIST = frozenset()
# git-lfs accepts surrounding whitespace and the legacy hawser URL, and pointers are under 1024 bytes.
LFS_POINTER = re.compile(rb"\A\s*version https://(?:git-lfs|hawser)\.github\.com/spec/")
LFS_POINTER_SIZE = 1024
CONTROL_CHARACTER = re.compile("[\x00-\x08\x0b\x0e-\x1f\x7f-\x9f]")
REGULAR_MODES = (b"100644", b"100755", b"120000")
# Every .lean file must be an ordinary non-executable file. The main-branch security audit
# refuses any other mode in the library, so one executable .lean file that lands holds the audit
# until a human attests it. (The audit refuses a library file that is not a .lean file whatever
# its mode, so the rule needs no library root and every caller of `pr_guards` applies it alike.)
LEAN_FILE_MODE = b"100644"
FORBIDDEN_CONTENT_LISTED = 20
# Git's own separators in attribute files (attr.c); Python's str.split would also split on
# Unicode spaces such as NBSP, which Git keeps inside a pattern.
GIT_BLANKS = " \t\r\n"
# Code points HFS+ ignores in file names (Git's is_hfs_dotgit), so `.git\u200cattributes`
# is `.gitattributes` there.
HFS_IGNORABLE = dict.fromkeys(
    [*range(0x200C, 0x2010), *range(0x202A, 0x202F), *range(0x206A, 0x2070), 0xFEFF])


def is_gitattributes(path):
    """Whether Git could read `path` as a `.gitattributes` file on some filesystem: names
    are compared case-insensitively, without HFS+ ignorable code points and without the
    trailing dots and spaces NTFS drops."""
    name = path.rsplit("/", 1)[-1].translate(HFS_IGNORABLE).rstrip(". ").lower()
    return name == ".gitattributes"


def _gitattributes_line(line):
    """The attribute tokens of one `.gitattributes` line, or None for a blank or comment line."""
    line = line.strip(GIT_BLANKS)
    if not line or line.startswith("#"):
        return None
    if line.startswith('"'):
        index, escaped = 1, False
        while index < len(line):
            if escaped:
                escaped = False
            elif line[index] == "\\":
                escaped = True
            elif line[index] == '"':
                break
            index += 1
        else:
            raise ValueError("unterminated quoted pattern")
        rest = line[index + 1:]
        if rest and rest[0] not in GIT_BLANKS:
            raise ValueError("text after a quoted pattern")
        return _git_split(rest)
    return _git_split(line)[1:]


def _git_split(text):
    return [token for token in re.split(f"[{re.escape(GIT_BLANKS)}]+", text) if token]


def gitattributes_problems(text):
    """Why a `.gitattributes` text could hide content from review; empty when it cannot.

    It rejects macro definitions, `binary`, any `filter` or `working-tree-encoding`,
    `linguist-generated` (which collapses a diff on the forge) unless unset or exactly
    `=false`, and `diff`, `merge` and `text` in any state but plainly set (`text=auto` is
    also fine). Unparseable lines fail closed.
    """
    problems = []
    for number, line in enumerate(text.split("\n"), 1):
        if line.strip(GIT_BLANKS).startswith("[attr]"):
            problems.append(f"line {number} defines an attribute macro")
            continue
        try:
            tokens = _gitattributes_line(line)
        except ValueError as error:
            problems.append(f"line {number} is unreadable ({error})")
            continue
        for token in tokens or ():
            state = token[:1] if token[:1] in "-!" else ""
            name, has_value, value = token[len(state):].partition("=")
            plain = not state and not has_value
            forbidden = (
                name in ("binary", "filter", "working-tree-encoding")
                or (name == "linguist-generated" and not state and value != "false")
                or (name in ("diff", "merge") and not plain)
                or (name == "text" and not plain and not (not state and value == "auto"))
            )
            if forbidden:
                problems.append(f"line {number} sets `{token}`")
    return problems


def _raw_records(raw):
    """(new mode, new OID, path) for each `git diff --raw -z --no-renames` record."""
    fields = raw.split(b"\0")
    if fields.pop() != b"" or len(fields) % 2:
        raise ValueError("malformed Git raw diff output")
    records = []
    for metadata, name in zip(fields[::2], fields[1::2]):
        parts = metadata.split(b" ")
        if len(parts) != 5 or not parts[0].startswith(b":") or not name:
            raise ValueError("malformed Git raw diff record")
        records.append((parts[1], parts[3].decode(), name))
    return records


def _read_blobs(git, oids):
    """Map each blob OID to its content with one `git cat-file --batch`."""
    unique = sorted(set(oids))
    if not unique:
        return {}
    output = git.run("cat-file", "--batch", input="".join(oid + "\n" for oid in unique).encode()).stdout
    blobs, offset = {}, 0
    for oid in unique:
        end = output.find(b"\n", offset)
        header = output[offset:end].split(b" ") if end >= 0 else []
        if len(header) != 3 or header[0].decode() != oid or header[1] != b"blob" or not header[2].isdigit():
            raise ValueError("unreadable Git blob")
        size = int(header[2])
        start = end + 1
        if output[start + size:start + size + 1] != b"\n":
            raise ValueError("truncated Git blob")
        blobs[oid] = output[start:start + size]
        offset = start + size + 1
    return blobs


def forbidden_content(git, base, head):
    """Sorted (path, reason) for each added or modified path a plain text diff cannot review,
    or that is a `.lean` file with a mode other than 100644.

    Deleted paths are never measured, so a file already on the base is untouched until a
    PR changes it (its content or its mode). Unreadable objects raise ValueError so that
    every caller fails closed.
    """
    git.commit(base)
    git.commit(head)
    raw = git.run("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--raw", "-z", "--no-abbrev",
                  "--diff-filter=AMT", base, head, "--").stdout
    found, blobs = [], []
    records = _raw_records(raw)
    for mode, oid, name in records:
        sha(oid)
        if mode == b"160000":
            continue
        if mode not in REGULAR_MODES:
            raise ValueError("unexpected Git file mode")
        blobs.append(oid)
    content = _read_blobs(git, blobs)
    for mode, oid, name in records:
        try:
            path = name.decode("utf-8")
        except UnicodeDecodeError:
            found.append((os.fsdecode(name), "its path is not valid UTF-8"))
            continue
        if mode == b"160000":
            found.append((path, "is a submodule (gitlink)"))
            continue
        data = content[oid]
        attributes = is_gitattributes(path)
        if attributes and mode == b"120000":
            found.append((path, "is a symbolic link"))
            continue
        if mode != LEAN_FILE_MODE and path.endswith(".lean"):
            kind = "is executable" if mode == b"100755" else "is a symbolic link"
            found.append((path, f"{kind} (mode {mode.decode()}); .lean files must be mode 100644"))
            continue
        if len(data) < LFS_POINTER_SIZE and LFS_POINTER.match(data):
            found.append((path, "is a Git LFS pointer"))
            continue
        if path not in TEXT_CONTENT_ALLOWLIST:
            if b"\0" in data:
                found.append((path, "contains a NUL byte"))
                continue
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                found.append((path, "is not valid UTF-8"))
                continue
            control = CONTROL_CHARACTER.search(text)
            if control:
                found.append((path, f"contains the control character U+{ord(control.group()):04X}"))
                continue
        else:
            text = data.decode("utf-8", errors="replace")
        if attributes:
            found.extend((path, problem) for problem in gitattributes_problems(text))
    return sorted(found)


def guard_violations(result):
    """One readable sentence per failed PR-level diff guard in a `pr_guards` result."""
    messages = []
    if result["too_large"]:
        messages.append(
            f"too large to review: +{result['additions']} / -{result['deletions']} lines across "
            f"{result['files']} files (cap: {REVIEW_ADDED_LINE_CAP} added lines, {REVIEW_REMOVED_LINE_CAP} removed "
            f"lines, {REVIEW_FILE_CAP} files; Lake-pin bumps are exempt from the line caps). "
            "Split it into smaller PRs, one topic each."
        )
    for name, lines in result["new_files_too_long"]:
        messages.append(
            f"{name}: new Lean files must be at most {NEW_FILE_LINE_CAP} lines (found {lines}). "
            "Split it, or grow an existing file (allowed up to 1500)."
        )
    if result.get("forbidden_content"):
        listed = result["forbidden_content"][:FORBIDDEN_CONTENT_LISTED]
        rest = len(result["forbidden_content"]) - len(listed)
        messages.append(
            "adds content a plain text diff cannot review: "
            + "; ".join(f"{path} {reason}" for path, reason in listed)
            + (f"; and {rest} more" if rest else "")
            + ". Every added or modified file must be UTF-8 text without NUL bytes or control "
            "characters; binary files, "
            "Git LFS pointers, submodules and .gitattributes that mark files binary or set a diff, "
            "merge or filter driver are not accepted. .lean files must be ordinary "
            "non-executable files (mode 100644): `git update-index --chmod=-x PATH` clears the "
            "executable bit."
        )
    if result.get("out_of_scope"):
        messages.append(
            "changes paths outside the library and the Lake pins, which need a human merge: "
            + ", ".join(result["out_of_scope"])
        )
    return messages


def pr_guards(git, base, head, *, lean_root="TauCeti", scope=True, large_refactor=False):
    """The PR-level diff guards, from local Git objects only.

    PR CI, `lake lint`, queue admission and the staging member policy all call this,
    so no forge's PR totals are consulted and the four cannot disagree. `base` is the
    exact merge base. `scope=False` leaves path scope to a caller with its own
    human-merge route; neither it nor `large_refactor` lifts the text-content guard
    (`forbidden_content`). Unreadable statistics raise ValueError, so callers fail closed.
    """
    result = review_size(git, base, head, large_refactor=large_refactor)
    result["forbidden_content"] = forbidden_content(git, base, head)
    result["out_of_scope"] = out_of_scope(changed_paths(git, base, head), lean_root) if scope else []
    result["violations"] = guard_violations(result)
    return result


def _cli_large_refactor(pr, git, head):
    """The CLI's `--large-refactor-pr OWNER/NAME#NUMBER` verdict, read with GH_READ_TOKEN."""
    if not pr:
        return False
    repo, _, number = pr.rpartition("#")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) or not number.isdigit():
        raise ValueError("--large-refactor-pr must be OWNER/NAME#NUMBER")
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from github_api import GitHub

    api = GitHub(max_wait=60)
    try:
        return large_refactor_head(lambda path: api.request("GET", path), repo, int(number), git, head)
    except (RuntimeError, ValueError, KeyError, TypeError) as error:
        # Unknown evidence never lifts a cap; the ordinary caps still apply.
        print(f"ci-git: large-refactor label unverified: {type(error).__name__}", file=sys.stderr)
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    identity = commands.add_parser("resolve")
    identity.add_argument("--repository", required=True)
    identity.add_argument("--head-repository", required=True)
    identity.add_argument("--head", required=True)
    identity.add_argument("--base-ref", required=True)
    identity.add_argument("--store", type=Path, required=True)
    identity.add_argument("--staging-ref")
    cli_source_arguments(identity)
    entry = commands.add_parser("tree-entry")
    entry.add_argument("--checkout", required=True)
    entry.add_argument("--commit", required=True)
    entry.add_argument("--path", required=True, choices=PINS)
    lint = commands.add_parser("lint-metadata")
    lint.add_argument("--checkout", required=True)
    lint.add_argument("--base", required=True)
    lint.add_argument("--head", required=True)
    size = commands.add_parser("review-size", help="measure a PR's rename-aware review size as JSON")
    size.add_argument("--checkout", required=True)
    size.add_argument("--base", required=True, help="exact merge base")
    size.add_argument("--head", required=True)
    size.add_argument("--large-refactor-pr", metavar="OWNER/NAME#NUMBER",
                      help="lift the size caps if this GitHub PR, at --head, has an admin's large-refactor "
                           "label (reads with GH_READ_TOKEN)")
    guards = commands.add_parser("pr-guards", help="run the PR-level diff guards as JSON")
    guards.add_argument("--checkout", required=True)
    guards.add_argument("--base", required=True, help="exact merge base")
    guards.add_argument("--head", required=True)
    guards.add_argument("--lean-root", default="TauCeti")
    guards.add_argument("--no-scope", action="store_true", help="leave path scope to the caller")
    guards.add_argument("--large-refactor-pr", metavar="OWNER/NAME#NUMBER",
                        help="lift the size caps if this GitHub PR, at --head, has an admin's large-refactor "
                             "label (reads with GH_READ_TOKEN)")
    scope = commands.add_parser("scope", help="print changed paths (one per line on stdin) needing a human merge")
    scope.add_argument("--lean-root", default="TauCeti")
    args = parser.parse_args()
    if args.command == "resolve":
        # A cancelled job signals this process, not the detached Git process group: turn SIGTERM
        # into SystemExit so run_process_group stops the transfer before Python exits.
        def cancel(signum, _frame):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            raise SystemExit(128 + signum)

        signal.signal(signal.SIGTERM, cancel)
    try:
        if args.command == "resolve":
            repository, head_repository, credential = cli_source_repositories(
                args.repository, args.head_repository, source_kind=args.source_kind,
                source_origin=args.source_origin, credential_origin=args.credential_origin,
            )
            token = (os.environ.get("CI_SOURCE_GIT_TOKEN") if args.source_kind is not None
                     else os.environ.get("CI_GIT_TOKEN") or os.environ.get("GH_TOKEN"))
            print(json.dumps(resolve(repository, head_repository, args.head, args.base_ref, args.store,
                                     staging_ref=args.staging_ref, token=token, credential_origin=credential)))
        elif args.command == "tree-entry":
            print(tree_entry(args.checkout, args.commit, args.path))
        elif args.command == "pr-guards":
            with object_reader(args.checkout) as git:
                exempt = _cli_large_refactor(args.large_refactor_pr, git, args.head)
                print(json.dumps(pr_guards(git, args.base, args.head, lean_root=args.lean_root,
                                           scope=not args.no_scope, large_refactor=exempt), sort_keys=True))
        elif args.command == "scope":
            for path in out_of_scope([line for line in sys.stdin.read().split("\n") if line], args.lean_root):
                print(path)
        elif args.command == "review-size":
            with object_reader(args.checkout) as git:
                exempt = _cli_large_refactor(args.large_refactor_pr, git, args.head)
                print(json.dumps(review_size(git, args.base, args.head, large_refactor=exempt), sort_keys=True))
        else:
            print(json.dumps(lint_metadata(args.checkout, args.base, args.head)))
    except (OSError, ValueError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        # Do not print network stderr or the environment: either could contain
        # credentials. Local identity diagnostics above are safe and actionable.
        transient = getattr(error, "transfer_exhausted", False)
        diagnostic = (f"Git operation exceeded its {error.timeout:g}-second deadline" if isinstance(error, subprocess.TimeoutExpired)
                      else f"Git operation exited {error.returncode}" if isinstance(error, subprocess.CalledProcessError) else str(error))
        parser.exit(TRANSIENT_EXIT if args.command == "resolve" and transient else 1, f"ci-git: {diagnostic}\n")


if __name__ == "__main__":
    main()
