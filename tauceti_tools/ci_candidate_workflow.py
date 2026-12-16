"""Trusted workflow ingress and data-only result production for source candidates."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from .assets.scripts import ci_checkout, ci_git
from .assets.scripts.github_api import APIError, Deferred, GitHub
from .ci_candidate import (
    MAX_MEMBER_MANIFEST_BYTES,
    MEMBER_MANIFEST_FILE,
    PR_LANE,
    CandidateRequest,
    ExecutionPolicy,
    artifact_name,
    canonical,
    check_run_metadata,
    check_workflow_context,
    make_receipt,
    make_result,
    read_json,
    receipt_artifact_name,
    requires_publication,
)
from .ci_candidate_evidence import EvidenceUnavailable, GitHubEvidence
from .forge import GITHUB, AmbiguousWrite, ForgeError, Forgejo, Incomplete, Unsupported
from .project import ConfigError, load
from .templates import materialize


def source_configuration_path(path):
    """Select a fixed trusted source-CI config while ordinary GitHub CI keeps its config.

    The caller provides its immutable workflow checkout, never a candidate checkout.
    This selector accepts no request field or candidate-chosen filename.
    """
    path = Path(path)
    dedicated = path.parent / ".tauceti" / "ci-source.toml"
    return dedicated if path.name == "tauceti.toml" and dedicated.is_file() else path


def load_request(
    policy_path, configuration_path, event_path, context, *, harness_file=".github/workflows/pr-build.yml"
):
    """Paths are selected by trusted workflow code, never by the dispatch payload."""
    policy = ExecutionPolicy.parse(
        read_json(Path(policy_path).read_bytes()), configuration=Path(configuration_path).read_bytes()
    )
    event = read_json(Path(event_path).read_bytes(), max_bytes=1024 * 1024)
    if not isinstance(event, dict) or event.get("action") != context.get("action"):
        raise ValueError("candidate event differs from workflow context")
    payload = event.get("client_payload")
    if not isinstance(payload, dict) or set(payload) != {"request"}:
        raise ValueError("invalid source candidate dispatch payload")
    request = CandidateRequest.parse(payload["request"], policy=policy)
    check_workflow_context(request, policy, context, harness_file=harness_file)
    return request, policy


# git.taucetiproject.org answers 502/504 under load. One such blip in a read at the start of a run
# would fail the whole run as infrastructure, so transient read failures are retried with backoff.
SOURCE_READ_DELAYS = (5, 15, 30)
# Git failures that another attempt cannot fix: a missing ref, an HTTP 4xx other than 408 or 429
# (as `git-remote-https` reports it), refused credentials, or objects that fail `fsck`.
DEFINITIVE_GIT_FAILURE = re.compile(
    rb"couldn't find remote ref|returned error: 4(?!08|29)\d\d|Authentication failed|could not read "
    rb"(?:Username|Password)|fsck error|fatal: bad object"
)


def source_read_sleep(seconds):
    time.sleep(seconds)


def transient_source_failure(error):
    """A failure worth retrying: a failed or stalled Git transfer, or a Forgejo read that hit HTTP
    408, 429 or 5xx or a transport error. 404s, authorization refusals, oversized or malformed
    responses and every integrity mismatch (`ValueError`) are definitive. Git stderr is matched
    here only; it never reaches a log."""
    if isinstance(error, subprocess.TimeoutExpired):
        return True
    if isinstance(error, subprocess.CalledProcessError):
        return not DEFINITIVE_GIT_FAILURE.search(error.stderr or b"")
    if not isinstance(error, ForgeError) or isinstance(error, (Incomplete, AmbiguousWrite, Unsupported)):
        return False
    # Status 0 is the client's transport failure (connection reset, timeout, TLS or protocol error).
    return error.status == 0 or error.status in {408, 429} or error.status >= 500


def retry_source_read(what, read, *, delays=None, sleep=None):
    """`read()`, retried after each transient failure with a jittered backoff from `delays`.

    The read is repeated whole and its result is verified by the caller only after one attempt
    succeeds, so a retry never changes which identities are checked."""
    delays = SOURCE_READ_DELAYS if delays is None else delays
    sleep = source_read_sleep if sleep is None else sleep
    for attempt, delay in enumerate((*delays, None), start=1):
        try:
            return read()
        except Exception as error:
            if delay is None or not transient_source_failure(error):
                raise
            # Name only the error type: Git stderr and API bodies never reach the log.
            print(
                f"::warning::{what}: attempt {attempt}/{len(delays) + 1} failed ({type(error).__name__}"
                f"{f' HTTP {error.status}' if getattr(error, 'status', 0) else ''}); retrying in about {delay} s",
                file=sys.stderr,
                flush=True,
            )
            sleep(delay + random.uniform(0, delay / 2))


def check_source_repository(policy, client):
    """Fresh native identity: repository-name reuse cannot select another repository."""
    if client.forge != policy.credential_origin:
        raise ValueError("source API client belongs to a different credential origin")
    value = retry_source_read(
        "the source repository identity", lambda: client.request("GET", f"repos/{policy.source.repository.name}")
    )
    if not isinstance(value, dict) or type(value.get("id")) is not int or value["id"] != policy.source.native_id:
        raise ValueError("source repository identity changed")
    if value.get("full_name") != policy.source.repository.name:
        raise ValueError("source repository name changed")


def retained_members(request, policy, context, *, token=None, client=None):
    """Read a request-bound data blob through an independently scoped native credential.

    No candidate checkout, executable configuration or request-chosen path is
    loaded. Commit/tree/blob links are checked with Git before the bounded blob
    read, just as they are for the publisher's toolchain pin.
    """
    check_workflow_context(request, policy, context)
    if request.member_manifest is None:
        raise ValueError("candidate does not use retained membership")
    client = client or Forgejo(policy.credential_origin, token=token, max_bytes=2 * MAX_MEMBER_MANIFEST_BYTES)
    check_source_repository(policy, client)
    with tempfile.TemporaryDirectory(prefix="source-members-") as directory:
        root = Path(directory)
        attempts = []

        def transfer():
            # Each attempt fetches into a new repository, so a lock or partial shallow state left by
            # an interrupted attempt cannot affect the next, and only the successful one is read.
            attempts.append(None)
            git = ci_git.Git(
                root / f"members-{len(attempts)}.git",
                root,
                token=token,
                token_origin=policy.credential_origin,
                follow_redirects=False,
            )
            command = git.command + [
                "fetch",
                "--quiet",
                "--no-tags",
                "--no-recurse-submodules",
                "--depth=1",
                "--filter=tree:1",
                policy.source.repository.clone_url,
                f"+{request.manifest_ref}:refs/ci/members",
            ]
            # A process group, so a stalled transfer stops git-remote-https too.
            ci_git.run_process_group(command, git.env, ci_git.GIT_TIMEOUT)
            return git

        git = retry_source_read("the member manifest fetch", transfer)
        actual = git.run("rev-parse", "refs/ci/members").stdout.decode().strip()
        if git.commit(actual) != request.member_manifest.commit:
            raise ValueError("retained membership commit differs from the request")
        commit_header = git.run("cat-file", "commit", actual).stdout.split(b"\n\n", 1)[0]
        entries = git.run("ls-tree", "-z", actual).stdout.split(b"\0")
        if len(entries) != 2 or entries[1] != b"":
            raise ValueError("retained membership tree must contain exactly one data file")
        metadata, name = entries[0].split(b"\t", 1)
        mode, kind, blob_id = metadata.split(b" ")
        if mode != b"100644" or kind != b"blob" or name != MEMBER_MANIFEST_FILE.encode():
            raise ValueError("retained membership must be an ordinary data file")
        blob_id = ci_git.sha(blob_id.decode("ascii"))
    blob = retry_source_read(
        "the member manifest blob",
        lambda: client.request("GET", f"repos/{policy.source.repository.name}/git/blobs/{blob_id}"),
    )
    manifest = request.member_manifest
    if (
        not isinstance(blob, dict)
        or blob.get("sha") != blob_id
        or blob.get("encoding") != "base64"
        or type(blob.get("size")) is not int
        or blob["size"] != manifest.size
        or not isinstance(blob.get("content"), str)
    ):
        raise ValueError("invalid retained membership blob")
    raw = base64.b64decode(blob["content"], validate=True)
    if len(raw) != manifest.size or hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest() != blob_id:
        raise ValueError("retained membership differs from its Git blob")
    bound = request.bind_members(raw, policy=policy)
    check_member_parents(bound, commit_header)
    check_source_repository(policy, client)
    return bound, raw


def check_member_parents(request, header):
    """The sole retained manifest ref keeps every accepted source history reachable."""
    parents = tuple(line[7:].decode("ascii") for line in header.split(b"\n") if line.startswith(b"parent "))
    if parents != request.accepted_heads:
        raise ValueError("retained manifest parents differ from accepted member heads")


def bootstrap(request, policy, context, configuration_path, scripts, *, policy_dir=None):
    """Expose portable build settings and explicit role identities, without legacy source bindings."""
    check_workflow_context(request, policy, context)
    project = load(str(configuration_path))
    if (
        project.repository_ref("content") != policy.source.repository
        or project.ci_repository_ref() != policy.execution.repository
        or project.branch != policy.base_branch
    ):
        raise ValueError("project source/execution bindings differ from CI policy")
    materialize(project, Path(scripts), policy_dir=Path(policy_dir) if policy_dir else None, source_ci=True)
    local = project._local_environment()
    configuration_path = str(Path(configuration_path).resolve())
    return {
        **{
            key: local[key]
            for key in (
                "TAUCETI_BASE_BRANCH",
                "TAUCETI_PROJECT_KEY",
                "TAUCETI_LEAN_ROOT",
                "TAUCETI_LEAN_ROOTS",
                "TAUCETI_ROADMAP_DIR",
                "TAUCETI_COMPLETED_DIR",
                "TAUCETI_CACHE_ARTIFACT_URL",
                "TAUCETI_CACHE_REVISION_URL",
            )
        },
        "TAUCETI_CONF": configuration_path,
        "TAUCETI_CONF_SOURCE": configuration_path,
        "TAUCETI_CONF_SNAPSHOT": configuration_path,
        "TAUCETI_SOURCE_CANDIDATE": "true",
        "TAUCETI_SOURCE_REPOSITORY": json.dumps(policy.source.record(), sort_keys=True),
        "TAUCETI_CI_EXECUTION_REPOSITORY": json.dumps(policy.execution.record(), sort_keys=True),
        "TAUCETI_CACHE_REPOSITORY": policy.execution.repository.name,
        "CI_SOURCE_REQUIRE_PUBLICATION": "true" if requires_publication(request, policy) else "false",
        # The workflow stages cache outputs for batch runs; a per-PR request must not.
        "CI_SOURCE_STAGE_CACHE": "false" if request.lane == PR_LANE else "true",
        "TAUCETI_UPSTREAMS": json.dumps(project.github_upstreams),
        "TAUCETI_CI_GITHUB_READ_REPOSITORIES": json.dumps(
            sorted(
                {
                    policy.execution.repository.name,
                    policy.harness.repository.name,
                    *(upstream["repo"] for upstream in project.github_upstreams),
                }
            )
        ),
        "TAUCETI_GITHUB_STATE_URL": "",
        # Restricted-path approval comes from the integrated native authority;
        # legacy GitHub Bors waivers never grant source approval.
        "MERGE_BACKEND": "queue",
        "TAUCETI_MERGE_BACKEND": "queue",
        "TAUCETI_BORS_URL": "",
        "TAUCETI_BORS_REPOSITORY_ID": "",
    }


def resolve(request, policy, context, store, *, token=None, client=None):
    """Fetch the authority-derived refs in one transfer and verify H/B/tree/members."""
    check_workflow_context(request, policy, context)
    client = client or Forgejo(policy.credential_origin, token=token)
    check_source_repository(policy, client)
    store = Path(store)
    if store.exists() or store.is_symlink():
        raise ValueError("candidate identity store must be new")
    with tempfile.TemporaryDirectory(prefix="source-candidate-home-") as home:
        git = ci_git.Git(store, home, token=token, token_origin=policy.credential_origin, follow_redirects=False)
        refs = [(request.retained_ref, "refs/ci/head"), (request.base, "refs/ci/base")]
        if request.member_manifest is not None:
            refs.append((request.manifest_ref, "refs/ci/members"))
        else:
            refs.extend((request.member_ref(m), f"refs/ci/member-{m.ref_key}") for m in request.accepted_members)
        git.fetch(policy.source.repository.clone_url, refs)
        for ref, expected in [
            ("refs/ci/head", request.head),
            ("refs/ci/base", request.base),
            *(
                ([("refs/ci/members", request.member_manifest.commit)])
                if request.member_manifest is not None
                else [(f"refs/ci/member-{m.ref_key}", m.head) for m in request.accepted_members]
            ),
        ]:
            actual = git.run("rev-parse", ref).stdout.decode().strip()
            if git.commit(actual) != expected:
                raise ValueError("retained source object differs from the request")
        if request.member_manifest is not None:
            check_member_parents(
                request, git.run("cat-file", "commit", request.member_manifest.commit).stdout.split(b"\n\n", 1)[0]
            )
            for head in request.accepted_heads:
                git.commit(head)
        if git.run("merge-base", "--all", request.base, request.head).stdout.decode().splitlines() != [request.base]:
            raise ValueError("candidate does not advance its exact source base")
        # The identity transfer deliberately omits trees. Read the tree OID
        # from the verified commit object without asking Git to walk its tree.
        if commit_tree(git, request.head) != request.tree:
            raise ValueError("candidate tree differs from the request")
    check_source_repository(policy, client)
    result = {
        "request_digest": request.digest,
        "head": request.head,
        "base": request.base,
        "mergebase": request.base,
        "tree": request.tree,
    }
    return result


TRANSFER_ERRORS = (subprocess.CalledProcessError, subprocess.TimeoutExpired)


class SourceTransfers:
    """Fetch exact commits from the source forge, or by SHA from the GitHub execution repository.

    The GitHub repository mirrors the source, and the mixed queue retains each batch tip and accepted
    head there (not the request's member manifest commit, which only the source forge holds), so a
    source forge outage (HTTP 504s from Forgejo) need not fail the build as infrastructure. Only
    commits the request already names are taken from GitHub, by SHA; the caller verifies every ref
    and object afterwards exactly as it does for the source forge. After one fallback the
    remaining transfers try GitHub first, so a down forge costs its retries once per job.
    """

    def __init__(self):
        self.degraded = False

    def run(self, what, from_source, from_mirror):
        (first_name, first), (second_name, second) = (("source forge", from_source), ("GitHub", from_mirror))[
            :: -1 if self.degraded else 1
        ]
        try:
            return first()
        except TRANSFER_ERRORS as error:
            if first_name == "source forge":
                self.degraded = True
            print(
                f"::warning::{what}: the {first_name} transfer failed ({type(error).__name__}); "
                f"fetching the same commits from the {second_name}",
                file=sys.stderr,
                flush=True,
            )
            first_error = error
        try:
            return second()
        except TRANSFER_ERRORS:
            print(f"::warning::{what}: the {second_name} transfer failed too", file=sys.stderr, flush=True)
            raise first_error from None


def commit_tree(git, commit):
    """The tree OID recorded in a verified commit object, read without walking the tree."""
    header = git.run("cat-file", "commit", commit).stdout.split(b"\n", 1)[0]
    if not header.startswith(b"tree "):
        raise ValueError("candidate commit has no tree identity")
    return ci_git.sha(header[5:].decode("ascii"))


def fetch(request, policy, context, workspace, *, token=None, client=None):
    """Use the complete-history source helper; credentials never enter the checkout.

    Each transfer falls back to the GitHub execution repository by commit SHA (`SourceTransfers`).
    The fetched head, base, tree and members (through the manifest commit from the source forge,
    or by their own SHAs from GitHub) are checked against the request whichever repository supplied
    them, so the fallback cannot change what is built."""
    check_workflow_context(request, policy, context)
    client = client or Forgejo(policy.credential_origin, token=token)
    check_source_repository(policy, client)
    transfers = SourceTransfers()

    def sources(repository, **credential):
        return ci_checkout.fetch_sources(
            repository, repository, request.head, request.base, request.base, workspace, **credential
        )

    value = transfers.run(
        "the candidate and its base",
        lambda: sources(policy.source.repository, token=token, credential_origin=policy.credential_origin),
        # GitHub reads are anonymous: the source credential never leaves its own origin.
        lambda: sources(policy.execution.repository),
    )
    with tempfile.TemporaryDirectory(prefix="source-member-home-") as home:
        git = ci_checkout.SourceGit(
            Path(value["store"]), home, token=token, token_origin=policy.credential_origin, follow_redirects=False
        )
        if commit_tree(git, request.head) != request.tree:
            raise ValueError("fetched candidate tree differs from the request")
        if request.member_manifest is not None:
            # Only the source forge retains the request's manifest commit. GitHub holds the
            # accepted heads (the queue retains them there) but not that request-specific
            # metadata commit, so the GitHub transfer fetches the heads themselves by SHA. Those
            # heads come from the membership `resolve` verified against the manifest commit and
            # its parents, and that membership is bound to the request by its digest.
            heads = request.accepted_heads

            def from_source():
                git.fetch_sources(policy.source.repository.clone_url, [(request.manifest_ref, "refs/ci/members")])
                return True

            def from_github():
                git.fetch_sources(
                    policy.execution.repository.clone_url,
                    [(head, f"refs/ci/accepted-{index}") for index, head in enumerate(heads)],
                )
                return False

            if transfers.run("the member manifest", from_source, from_github):
                if (
                    git.commit(git.run("rev-parse", "refs/ci/members").stdout.decode().strip())
                    != request.member_manifest.commit
                ):
                    raise ValueError("fetched member manifest differs from the request")
                check_member_parents(
                    request,
                    git.run("cat-file", "commit", request.member_manifest.commit).stdout.split(b"\n\n", 1)[0],
                )
            else:
                for index, head in enumerate(heads):
                    if git.run("rev-parse", f"refs/ci/accepted-{index}").stdout.decode().strip() != head:
                        raise ValueError("fetched member differs from the accepted head")
            for head in heads:
                git.commit(head)
            git.run("commit-graph", "write", "--reachable")
        else:
            members = request.accepted_members
            transfers.run(
                "the accepted members",
                lambda: git.fetch_sources(
                    policy.source.repository.clone_url,
                    [(request.member_ref(m), f"refs/ci/member-{m.ref_key}") for m in members],
                ),
                lambda: git.fetch_sources(
                    policy.execution.repository.clone_url,
                    [(m.head, f"refs/ci/member-{m.ref_key}") for m in members],
                ),
            )
            for member in request.accepted_members:
                if git.run("rev-parse", f"refs/ci/member-{member.ref_key}").stdout.decode().strip() != member.head:
                    raise ValueError("fetched member differs from the accepted head")
    check_source_repository(policy, client)
    if transfers.degraded:
        value["source_fallback"] = "github"
    return value


MEMBER_REJECTION_PREFIX = "MEMBER-POLICY-REJECTED "
# The identity trailers the merge queue writes on each member's squash commit (TauCetiWorker
# `tauceti_queue/chain.py`). A repair appends its explanation after them, so any line may hold them.
CHAIN_TRAILER = re.compile(r"^(Source-PR|Accepted-Head):[ \t]+(\S.*?)\s*$", re.M)


def batch_commits(git, base, head, members):
    """Each member's own commit in the candidate's chain, as `{member: (commit, parent)}`.

    The queue builds a batch as one single-parent squash commit per member on the base, each naming
    its member in `Source-PR` (ending in `#<number>` on every forge) and `Accepted-Head` trailers that
    survive every rebase and repair. A member is mapped only when exactly one first-parent commit
    between the base and the head carries exactly one value of each trailer, matching its accepted
    head and number, and that commit has a single parent. Anything else (no trailers, a duplicate, a
    merge commit) leaves the member unmapped, and the caller measures its accepted head instead.
    """
    raw = git.run("log", "-z", "--first-parent", "--format=%H %P%n%B", f"{base}..{head}", "--").stdout
    found = {}
    for entry in raw.decode("utf-8", "replace").split("\0"):
        identity, _, message = entry.strip("\n").partition("\n")
        if not identity:
            continue
        commit, *parents = identity.split()
        values = {"Source-PR": set(), "Accepted-Head": set()}
        for token, value in CHAIN_TRAILER.findall(message):
            values[token].add(value)
        if len(values["Source-PR"]) != 1 or len(values["Accepted-Head"]) != 1:
            continue
        (source_pr,), (accepted,) = values["Source-PR"], values["Accepted-Head"]
        number = source_pr.rpartition("#")[2]
        if number.isdigit():
            found.setdefault((accepted, int(number)), []).append((commit, parents))
    mapped = {}
    for member in members:
        commits = found.get((member.head, member.pr), [])
        same = sum(1 for other in members if (other.head, other.pr) == (member.head, member.pr))
        if same == 1 and len(commits) == 1 and len(commits[0][1]) == 1:
            mapped[member] = (ci_git.sha(commits[0][0]), ci_git.sha(commits[0][1][0]))
    return mapped


# Lake configuration has its own attestation, which accepts only a narrow class of changes; an admin
# approval never carries it into a shared source candidate (the queue agrees: TauCetiWorker
# `scope_grants.UNGRANTED_PATHS`).
UNGRANTED_PATHS = frozenset({"lakefile.toml", "lakefile.lean"})


def member_scope_approval(request, policy, context, workspace, *, approvals, administrator, lean_root="TauCeti"):
    """Whether a repository admin approved every path of this candidate outside the library scope.

    Source-candidate CI otherwise fails `scope` on any such path (`ci_git.out_of_scope`). The GitHub
    batch route accepts them when the queue records an admin approval of the member that changes
    them (`bors_scope_approval.py`); this applies the same authority, per commit:

    - every first-parent commit of the candidate that changes a path outside the scope is a
      single-parent queue squash commit whose `Source-PR` and `Accepted-Head` trailers name exactly
      one GitHub member, and that member's own diff (its merge base with the candidate base to its
      accepted head) changes each of those paths;
    - each such member has exactly one approval in `approvals()` (the queue's observation feed),
      equal to `{pr, actor_id, head_sha: accepted head, merge_base_sha: that merge base}`, and
      `administrator(actor_id)` says the actor is a repository admin now;
    - each of those paths has in the commit exactly the entry (mode and object, or absence) it has at
      the member's accepted head, so neither a repair nor a replay changes what the admin approved.

    A native member, a new head or a repair that adds such a path to another member's commit is never
    approved, nor is a Lake configuration change (`UNGRANTED_PATHS`). Returns `{}` when the
    candidate has no such path, `{"SOURCE_SCOPE_APPROVED": "1"}`, `{"SOURCE_SCOPE_REFUSED": "1"}`, or,
    when the feed, a permission or a tree cannot be read, `{"SOURCE_SCOPE_APPROVAL_UNAVAILABLE": "1"}`,
    which the workflow reports as an infrastructure result to retry rather than a scope failure to
    repair. Restricted paths with neither approval nor refusal recorded are also infrastructure.
    """
    check_workflow_context(request, policy, context)
    objects = Path(workspace) / ci_checkout.STORE / "objects"
    github = next((source for source in policy.member_sources if source.repository.forge == GITHUB), None)

    def refuse(reason):
        print(f"::notice::restricted paths are not admin-approved for this candidate: {reason}", flush=True)
        return {"SOURCE_SCOPE_REFUSED": "1"}

    def unavailable(reason):
        print(f"::warning::restricted path approvals cannot be checked now: {reason}", flush=True)
        return {"SOURCE_SCOPE_APPROVAL_UNAVAILABLE": "1"}

    def tree_entry(commit, path):
        out = git.run("--literal-pathspecs", "ls-tree", "-z", "--full-tree", commit, "--", path).stdout
        for record in out.split(b"\0"):
            meta, _, name = record.partition(b"\t")
            if os.fsdecode(name) == path:
                return meta
        return None

    with tempfile.TemporaryDirectory(prefix="source-member-scope-") as home:
        git = ci_git.Git(Path(home) / "reader.git", home, objects=objects)
        git.commit(request.head)
        git.commit(request.base)
        if not ci_git.out_of_scope(ci_git.changed_paths(git, request.base, request.head), lean_root):
            return {}
        if github is None:
            return refuse("no GitHub member source can hold an approval")
        try:
            feed = approvals()
        except Exception as error:  # noqa: BLE001 - unreadable authority never approves
            return unavailable(f"the queue's approval feed is unavailable ({type(error).__name__})")
        if not isinstance(feed, list):
            return unavailable("the queue's approval feed has no approval list")
        members = {}
        for member in request.accepted_members:
            if (member.source or policy.source) == github:
                members.setdefault((member.pr, member.head), []).append(member)
        approved = {}

        def own_paths(number, head):
            """The member's restricted paths when its approval holds, else None."""
            if (number, head) in approved:
                return approved[(number, head)]
            approved[(number, head)] = None
            git.commit(head)
            comparison = git.run("merge-base", "--all", request.base, head, check=False)
            if comparison.returncode not in (0, 1) or (comparison.returncode == 1 and comparison.stdout):
                raise ValueError("merge base unreadable")
            bases = comparison.stdout.decode().split()
            if len(bases) != 1:
                return None
            merge_base = bases[0]
            matches = [entry for entry in feed if isinstance(entry, dict) and entry.get("pr") == number]
            if len(matches) != 1:
                return None
            actor = matches[0].get("actor_id")
            if matches[0] != {"pr": number, "actor_id": actor, "head_sha": head, "merge_base_sha": merge_base}:
                return None
            if type(actor) is not int or actor <= 0 or not administrator(actor):
                return None
            approved[(number, head)] = frozenset(
                ci_git.out_of_scope(ci_git.changed_paths(git, merge_base, head), lean_root)
            )
            return approved[(number, head)]

        raw = git.run("log", "-z", "--first-parent", "--format=%H %P%n%B", f"{request.base}..{request.head}", "--")
        for entry in raw.stdout.decode("utf-8", "replace").split("\0"):
            identity, _, message = entry.strip("\n").partition("\n")
            if not identity:
                continue
            commit, *parents = identity.split()
            if len(parents) != 1:
                return refuse(f"commit {commit} is not a single-parent queue commit")
            restricted = ci_git.out_of_scope(ci_git.changed_paths(git, parents[0], commit), lean_root)
            if not restricted:
                continue
            values = {"Source-PR": set(), "Accepted-Head": set()}
            for token, value in CHAIN_TRAILER.findall(message):
                values[token].add(value)
            if len(values["Source-PR"]) != 1 or len(values["Accepted-Head"]) != 1:
                return refuse(f"commit {commit} changes restricted paths and names no single member")
            (source_pr,), (accepted,) = values["Source-PR"], values["Accepted-Head"]
            prefix = github.repository.name + "#"
            number = source_pr[len(prefix):] if source_pr.startswith(prefix) else ""
            if not number.isdigit() or str(int(number)) != number or not re.fullmatch(r"[0-9a-f]{40}", accepted):
                return refuse(f"commit {commit} changes restricted paths for no GitHub member")
            if len(members.get((int(number), accepted), [])) != 1:
                return refuse(f"commit {commit} names no unique GitHub member of this candidate")
            try:
                allowed = own_paths(int(number), accepted)
            except Exception as error:  # noqa: BLE001 - unreadable authority never approves
                return unavailable(f"the approval of #{number} cannot be checked ({type(error).__name__})")
            if allowed is None:
                return refuse(f"#{number} at {accepted} has no current repository admin approval")
            if not set(restricted) <= allowed:
                return refuse(f"commit {commit} changes restricted paths #{number} itself does not change")
            if UNGRANTED_PATHS.intersection(restricted):
                return refuse(f"commit {commit} changes the Lake configuration, which an approval never carries")
            try:
                moved = any(tree_entry(commit, path) != tree_entry(accepted, path) for path in restricted)
            except subprocess.CalledProcessError as error:
                return unavailable(f"a tree of #{number} cannot be read ({type(error).__name__})")
            if moved:
                return refuse(f"commit {commit} differs from the approved head of #{number} in a restricted path")
    return {"SOURCE_SCOPE_APPROVED": "1"}


def member_size_policy(request, policy, context, workspace, *, read=None):
    """Apply the shared PR-level diff guards to each member's diff as it lands, from local Git objects.

    A member is measured by its own commit in the candidate's chain against that commit's parent,
    which is exactly what landing the batch adds for it. A repair inside the batch, such as splitting a
    too-long new file, therefore counts. A member whose chain commit cannot be identified (see
    `batch_commits`) is measured by its accepted head against its merge base with the candidate base.

    Each rejected member is also named in `rejected_members` and on one
    `MEMBER-POLICY-REJECTED {json}` line, with its accepted head and, when measured in the chain,
    `batch_commit` and `parent`, so the queue can repair or withdraw exactly that member.

    A GitHub member whose PR, still at its accepted head, carries a repository admin's
    `large-refactor` label (`ci_git.large_refactor_head`) skips the three size caps. `read` is
    the GitHub REST reader; without one, or for a member of another forge, the caps apply.
    """
    check_workflow_context(request, policy, context)
    objects = Path(workspace) / ci_checkout.STORE / "objects"
    values = {"SOURCE_SIZE_POLICY_COMPLETE": "1"}
    rejected = []

    def reject(member, reasons, size=None, chained=None):
        source = member.source or policy.source
        record = {
            "source_pr": member.pr,
            "source": source.record(),
            "source_forge": source.repository.forge.key,
            "head": member.head,
            "measured": "batch-commit" if chained else "accepted-head",
            "reasons": reasons,
        }
        if chained:
            record.update(batch_commit=chained[0], parent=chained[1])
        if size is not None:
            record.update(additions=size["additions"], deletions=size["deletions"], files=size["files"])
        rejected.append(record)
        print(MEMBER_REJECTION_PREFIX + json.dumps(record, sort_keys=True), flush=True)

    with tempfile.TemporaryDirectory(prefix="source-member-policy-") as home:
        git = ci_git.Git(Path(home) / "reader.git", home, objects=objects)
        git.commit(request.head)
        git.commit(request.base)
        chained = batch_commits(git, request.base, request.head, request.accepted_members)
        for member in request.accepted_members:
            git.commit(member.head)
            if member in chained:
                commit, parent = chained[member]
            else:
                comparison = git.run("merge-base", "--all", request.base, member.head, check=False)
                if comparison.returncode == 1 and not comparison.stdout:
                    values["SOURCE_MEMBER_POLICY_REJECTED"] = "1"
                    reject(member, ["no merge base with the candidate base"])
                    continue
                comparison.check_returncode()
                bases = comparison.stdout.decode().splitlines()
                if len(bases) != 1:
                    values["SOURCE_MEMBER_POLICY_REJECTED"] = "1"
                    reject(member, ["no unique merge base with the candidate base"])
                    continue
                parent, commit = bases[0], member.head
            # The same shared guards as PR CI, `lake lint` and queue admission. Path scope
            # keeps its own human-merge route, so only the size guards apply here.
            source = (member.source or policy.source).repository
            exempt = False
            if read is not None and source.forge == GITHUB:
                try:
                    exempt = ci_git.large_refactor_head(read, source.name, member.pr, git, member.head)
                except (EvidenceUnavailable, OSError, ValueError, KeyError, TypeError):
                    exempt = False  # Unknown evidence never lifts a cap.
                if exempt:
                    values["LARGE_REFACTOR_MEMBERS"] = " ".join(
                        filter(None, (values.get("LARGE_REFACTOR_MEMBERS"), str(member.pr))))
            try:
                size = ci_git.pr_guards(git, parent, commit, scope=False, large_refactor=exempt)
            except ValueError:
                values["DIFF_UNKNOWN"] = "1"
                values["SOURCE_SIZE_POLICY_COMPLETE"] = "0"
                continue
            if size["too_large"]:
                values["TOO_LARGE"] = "1"
            if size["new_files_too_long"]:
                values["NEWFILE_TOO_LONG"] = "1"
            if size["forbidden_content"]:
                values["CONTENT_FORBIDDEN"] = "1"
            if size["violations"]:
                reject(member, size["violations"], size, chained.get(member))
    if rejected:
        values["rejected_members"] = rejected
    return values


def bump_policy(request, policy, context, configuration_path, base, mergebase, checkout):
    """Distinguish rejected pins from a failed external lookup/resolution."""
    from .upstreams import ResolutionUnavailable, guard

    check_workflow_context(request, policy, context)
    project = load(str(configuration_path))
    try:
        guard(project, Path(base), Path(mergebase), Path(checkout))
    except (ResolutionUnavailable, OSError, subprocess.SubprocessError, KeyError, TypeError):
        return {"INFRA": "1"}
    except (ConfigError, ValueError):
        return {"BUMP_BAD": "1", "INFRA": "1"}
    return {"BUMP_VALIDATED": "1"}


def toolchain_pin(request, policy, context, store, *, token=None, client=None):
    """The publisher reads one blob bound to the retained commit's verified root tree.

    No candidate checkout or configuration is loaded on the publisher. A shallow
    tree-only transfer plus one immutable blob read avoids cloning full histories
    again and never resolves an ambiguous SHA-looking branch through contents APIs.
    """
    check_workflow_context(request, policy, context, harness_file=".github/workflows/publish-lake-cache.yml")
    client = client or Forgejo(policy.credential_origin, token=token, max_bytes=64 * 1024)
    check_source_repository(policy, client)
    store = Path(store)
    if store.exists() or store.is_symlink():
        raise ValueError("toolchain identity store must be new")
    with tempfile.TemporaryDirectory(prefix="source-toolchain-home-") as home:
        git = ci_git.Git(store, home, token=token, token_origin=policy.credential_origin, follow_redirects=False)
        git.run(
            "fetch",
            "--quiet",
            "--no-tags",
            "--no-recurse-submodules",
            "--depth=1",
            "--filter=tree:1",
            policy.source.repository.clone_url,
            f"+{request.retained_ref}:refs/ci/head",
        )
        actual = git.run("rev-parse", "refs/ci/head").stdout.decode().strip()
        if git.commit(actual) != request.head:
            raise ValueError("publisher retained commit differs from the request")
        header = git.run("cat-file", "commit", actual).stdout.split(b"\n", 1)[0]
        if header != b"tree " + request.tree.encode("ascii"):
            raise ValueError("publisher candidate tree differs from the request")
        entries = git.run("ls-tree", "-z", actual, "--", "lean-toolchain").stdout.split(b"\0")
        if len(entries) != 2 or entries[1] != b"":
            raise ValueError("publisher toolchain pin is unavailable")
        metadata, name = entries[0].split(b"\t", 1)
        mode, kind, blob_id = metadata.split(b" ")
        if mode not in {b"100644", b"100755"} or kind != b"blob" or name != b"lean-toolchain":
            raise ValueError("publisher toolchain pin must be an ordinary file")
        blob_id = ci_git.sha(blob_id.decode("ascii"))
    blob = client.request("GET", f"repos/{policy.source.repository.name}/git/blobs/{blob_id}")
    if (
        not isinstance(blob, dict)
        or blob.get("sha") != blob_id
        or blob.get("encoding") != "base64"
        or type(blob.get("size")) is not int
        or not 0 < blob["size"] <= 512
        or not isinstance(blob.get("content"), str)
    ):
        raise ValueError("invalid immutable toolchain blob")
    raw = base64.b64decode(blob["content"], validate=True)
    if len(raw) != blob["size"] or hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest() != blob_id:
        raise ValueError("toolchain blob differs from its Git identity")
    if not re.fullmatch(rb"leanprover/lean4:[A-Za-z0-9][A-Za-z0-9_.-]*\n?", raw):
        raise ValueError("candidate toolchain is not an official Lean channel")
    check_source_repository(policy, client)
    return raw


class PublicationPending(EvidenceUnavailable):
    """Authenticated job/step evidence is not complete yet; retry within the deadline."""


class PublicationLagging(EvidenceUnavailable):
    """Completed evidence that a lagging Jobs API can serve briefly; retry within a short grace."""


# A completed publisher whose step or job records still look partial or out of
# order is re-read for this long before the finalizer decides "infrastructure":
# during GitHub incidents step records have lagged job completion. Definitive
# mismatches (isolation, conclusions, run metadata) never wait for it.
PUBLICATION_LAG_GRACE = 180


def printable(text, limit, unsafe=r"[^A-Za-z0-9 ._:+/@=-]"):
    """Keep one line of plain text: no control characters, `%` escapes or `::` command syntax."""
    text = re.sub(unsafe, "?", text, flags=re.ASCII)
    while "::" in text:
        text = text.replace("::", ":?")
    return text[:limit] + ("..." if len(text) > limit else "")


def observed(value, limit=80):
    """Render an API value for a workflow warning; these fields carry no credentials."""
    if value is None or isinstance(value, (bool, int)):
        return str(value)
    if isinstance(value, str):
        return printable(value, limit)
    if isinstance(value, list):
        return "[" + ",".join(observed(item, 40) for item in value[:12]) + (",..." if len(value) > 12 else "") + "]"
    return f"<{type(value).__name__}>"


def publication_warning(reason):
    text = printable(str(reason), 800, unsafe=r"[^A-Za-z0-9 ._:+/@=,;'()<>\[\]?-]")
    print(f"::warning::source candidate publication not verified: {text}", flush=True)


def publication_timestamp(value):
    """Normalize bounded RFC3339 times to the job/run API's whole-second precision."""
    if value is None:
        raise PublicationPending("missing publication execution timestamp")
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})", value, re.ASCII
    ):
        raise EvidenceUnavailable(f"invalid publication execution timestamp {observed(value)}")
    try:
        # Fractions are intentionally discarded before parsing, including on
        # Python 3.10 whose fromisoformat accepts fewer fractional formats.
        seconds = re.sub(r"\.\d{1,9}(?=Z|[+-])", "", value)
        return datetime.fromisoformat(seconds.replace("Z", "+00:00")).astimezone(timezone.utc)
    except (ValueError, OverflowError) as error:
        raise EvidenceUnavailable(f"invalid publication execution timestamp {observed(value)}") from error


PENDING_STATUSES = frozenset({None, "queued", "in_progress", "waiting", "pending", "requested"})
def reject_recorded_failure(role, job):
    """Recorded failures decide before any wait for missing or lagging evidence."""
    status, conclusion = job.get("status"), job.get("conclusion")
    if status not in PENDING_STATUSES | {"completed"}:
        raise EvidenceUnavailable(f"{role} status {observed(status)}")
    if conclusion is not None and conclusion != "success":
        raise EvidenceUnavailable(f"{role} conclusion {observed(conclusion)}")


CONFIRMATION_STEP = "Confirm the exact revision map on the public endpoint"


def publication_execution(run, builder, publisher):
    """Return True for this attempt's ordered, successful publication; raise otherwise.

    Reused jobs can have new IDs/current run_attempt but retain old timestamps.
    Raises PublicationPending for evidence still being written, PublicationLagging
    for completed evidence that can be a lagging read, and EvidenceUnavailable
    for a definitive mismatch.
    """
    for role, entry in (("build job", builder), ("publisher job", publisher)):
        reject_recorded_failure(role, entry)
    attempt_start = publication_timestamp(run.get("run_started_at"))
    build_start = publication_timestamp(builder.get("started_at"))
    if build_start <= attempt_start:
        # A build job reused from an earlier attempt; settled data, not lag.
        raise EvidenceUnavailable(
            f"build job started {observed(builder.get('started_at'))}, not after this attempt's"
            f" start {observed(run.get('run_started_at'))}"
        )
    build_end = publication_timestamp(builder.get("completed_at"))
    publish_start = publication_timestamp(publisher.get("started_at"))
    publish_end = publication_timestamp(publisher.get("completed_at"))
    steps = publisher.get("steps")
    if steps is None:
        raise PublicationPending("missing publisher step evidence")
    if not isinstance(steps, list):
        raise EvidenceUnavailable(f"publisher steps are {observed(steps)}")
    confirmations = [step for step in steps if isinstance(step, dict) and step.get("name") == CONFIRMATION_STEP]
    if not confirmations and not steps:
        raise PublicationPending("missing publisher confirmation")
    if not confirmations:
        names = [step.get("name") if isinstance(step, dict) else step for step in steps]
        raise PublicationLagging(f"publisher confirmation step missing from {len(steps)} steps {observed(names)}")
    if len(confirmations) != 1:
        raise EvidenceUnavailable(f"publisher confirmation step appears {len(confirmations)} times")
    confirmation = confirmations[0]
    for role, entry in (("build job", builder), ("publisher job", publisher), ("confirmation step", confirmation)):
        status, conclusion = entry.get("status"), entry.get("conclusion")
        if status in PENDING_STATUSES:
            raise PublicationPending("publication execution is not complete")
        if status != "completed":
            raise EvidenceUnavailable(f"{role} status {observed(status)}")
        if conclusion is None:
            raise PublicationPending("publication conclusion is not available")
        if conclusion != "success":
            raise EvidenceUnavailable(f"{role} conclusion {observed(conclusion)}")
    confirm_start = publication_timestamp(confirmation.get("started_at"))
    confirm_end = publication_timestamp(confirmation.get("completed_at"))
    # Strictly later: equal second-resolution timestamps cannot distinguish a
    # reused job from a fresh execution in an immediately requested rerun.
    if not build_start <= build_end <= publish_start <= confirm_start <= confirm_end <= publish_end:
        times = (
            ("build", builder.get("started_at")),
            ("build end", builder.get("completed_at")),
            ("publish", publisher.get("started_at")),
            ("confirm", confirmation.get("started_at")),
            ("confirm end", confirmation.get("completed_at")),
            ("publish end", publisher.get("completed_at")),
        )
        raise PublicationLagging(
            "execution timestamps out of order (need build <= build end <= publish <= confirm"
            " <= confirm end <= publish end): " + ", ".join(f"{name} {observed(value)}" for name, value in times)
        )
    return True


def publication_verdict(
    request, policy, context, reader, *, clock=time.monotonic, sleep=time.sleep, warn=publication_warning
):
    """Require this attempt's isolated publisher and its exact-map confirmation."""
    if not requires_publication(request, policy):
        return "not_required"
    start = clock()
    acquired = False
    lagging_since = None
    reason = "publisher job never completed within the finalizer deadline"

    lag_reason = None
    publisher_completed = False

    def infrastructure(why):
        warn(why)
        return "infrastructure"

    def lag_timeout():
        return infrastructure(f"{lag_reason}; then {reason} (after {int(clock() - lagging_since)} s of re-reads)")

    def lag_expired():
        return lagging_since is not None and clock() - lagging_since >= PUBLICATION_LAG_GRACE

    while clock() - start < 2700:  # within the finalizer job's 55 min; the publisher may run 40
        try:
            run = reader.get(f"/actions/runs/{context['run_id']}")
            value = reader.get(f"/actions/runs/{context['run_id']}/attempts/{context['attempt']}/jobs?per_page=100")
        except EvidenceUnavailable as error:
            reason = f"Jobs API read failed: {error}"
            if lag_expired():
                return lag_timeout()
            if not acquired and clock() - start >= 300:
                return infrastructure(f"no publisher runner within 300 s; last {reason}")
            sleep(30)
            continue
        check_run_metadata(
            request, policy, run, run_id=context["run_id"], attempt=context["attempt"], require_completed=False
        )
        try:
            if (
                not isinstance(value, dict)
                or not isinstance(value.get("jobs"), list)
                or type(value.get("total_count")) is not int
                or len(value["jobs"]) > 100
            ):
                raise EvidenceUnavailable("incomplete publisher job evidence")
            def matching(suffix, jobs=value["jobs"]):
                return [
                    job
                    for job in jobs
                    if isinstance(job, dict)
                    and isinstance(job.get("name"), str)
                    and (job["name"] == suffix or job["name"].endswith(" / " + suffix))
                ]

            publishers, builders = matching("publish-merge-group-cache / publish"), matching("sandboxed-build")
            if len(publishers) > 1 or len(builders) > 1:
                raise EvidenceUnavailable(
                    f"ambiguous jobs: {len(publishers)} publisher and {len(builders)} sandboxed-build jobs"
                )
            for role, jobs in (("publisher job", publishers), ("build job", builders)):
                for job in jobs:
                    reject_recorded_failure(role, job)
            if publishers and publishers[0].get("status") == "completed":
                publisher_completed = True
            if value["total_count"] != len(value["jobs"]):
                raise PublicationLagging(
                    f"jobs response total_count {value['total_count']} but {len(value['jobs'])} jobs listed"
                )
            if not builders:
                raise PublicationLagging(f"no sandboxed-build job among {len(value['jobs'])} jobs")
            verdict = None
            if publishers:
                job = publishers[0]
                runner = job.get("runner_id")
                isolated = False
                if type(runner) is int and runner > 0:
                    acquired = True
                    build_runner = builders[0].get("runner_id")
                    expected = context.get("publisher_runner", "ubuntu-24.04")
                    if expected == "ubuntu-24.04":
                        runner_matches = (
                            job.get("runner_group_id") == 0
                            and job.get("runner_group_name") == "GitHub Actions"
                            and job.get("labels") == ["ubuntu-24.04"]
                        )
                    else:
                        # This selector comes only from the protected caller input,
                        # outside the candidate sandbox. Require explicit group
                        # membership as well as every requested label; plain custom
                        # labels cannot establish publisher isolation.
                        runner_matches = (
                            isinstance(expected, dict)
                            and set(expected) == {"group", "labels"}
                            and isinstance(expected["group"], str)
                            and bool(expected["group"])
                            and isinstance(expected["labels"], list)
                            and bool(expected["labels"])
                            and all(isinstance(label, str) and label for label in expected["labels"])
                            and "self-hosted" in expected["labels"]
                            and type(job.get("runner_group_id")) is int
                            and job["runner_group_id"] > 0
                            # Jobs API lowercases custom group names even though
                            # the group configuration preserves their case.
                            and isinstance(job.get("runner_group_name"), str)
                            and job["runner_group_name"].casefold() == expected["group"].casefold()
                            and isinstance(job.get("labels"), list)
                            and all(isinstance(label, str) for label in job["labels"])
                            and sorted(job["labels"]) == sorted(expected["labels"])
                        )
                    if (
                        not runner_matches
                        or type(build_runner) is not int
                        or build_runner <= 0
                        or build_runner == runner
                    ):
                        raise EvidenceUnavailable(
                            "publisher did not acquire the caller's isolated runner: publisher runner"
                            f" {observed(runner)} group {observed(job.get('runner_group_id'))}"
                            f" {observed(job.get('runner_group_name'))} labels {observed(job.get('labels'))};"
                            f" build runner {observed(build_runner)}"
                        )
                    isolated = True
                if job.get("status") == "completed":
                    if not isolated:
                        raise EvidenceUnavailable(f"completed publisher has runner_id {observed(runner)}")
                    if job.get("conclusion") != "success":
                        raise EvidenceUnavailable(f"publisher job conclusion {observed(job.get('conclusion'))}")
                    try:
                        publication_execution(run, builders[0], job)
                        verdict = "success"
                    except PublicationPending as error:
                        reason = f"publisher completed but {error}"
                        verdict = "pending"
        except PublicationLagging as error:
            lagging_since = clock() if lagging_since is None else lagging_since
            lag_reason = reason = str(error)
            if lag_expired():
                return infrastructure(f"{lag_reason} (still after {int(clock() - lagging_since)} s of re-reads)")
            sleep(30)
            continue
        except EvidenceUnavailable as error:
            return infrastructure(str(error))
        if not publisher_completed:
            # Only a clean read before any completed publisher restarts the
            # grace; once one completed, pending, failed or partial rereads
            # (even ones missing the publisher) keep its clock.
            lagging_since = None
        if verdict == "success":
            return "success"
        if lag_expired():
            return lag_timeout()
        if verdict is None and not acquired and clock() - start >= 300:
            return infrastructure("publisher job acquired no runner within 300 s")
        sleep(30)
    return infrastructure(f"finalizer deadline reached; last observation: {reason}")


def finalize(request, policy, context, evidence, *, reader=None):
    check_workflow_context(request, policy, context)
    if not isinstance(evidence, dict) or set(evidence) != {
        "job_result",
        "build_state",
        "scope",
        "bump_guard",
        "publication_staged",
        "tested_commit",
        "tested_tree",
        "scope_complete",
        "scope_rejected",
        "pins_known",
        "bump_complete",
        "size_complete",
        "infrastructure",
        "build_outcome",
        "source_check",
    }:
        raise ValueError("invalid trusted build evidence")
    tested_commit, tested_tree = evidence.get("tested_commit"), evidence.get("tested_tree")
    identity = tested_commit == request.head and tested_tree == request.tree
    if not identity:
        tested_commit = tested_tree = None
    state = evidence.get("build_state")
    # A pre-build source check that rejected the tested sources decides the build as
    # failed even though the build step itself was skipped.
    decided = evidence.get("build_outcome") in {"success", "failure"} or (
        evidence.get("source_check") == "failure" and state == "failure"
    )
    build = (
        state
        if identity
        and state in {"success", "failure"}
        and evidence.get("job_result") in {"success", "failure"}
        and evidence.get("infrastructure") != "1"
        and decided
        else "infrastructure"
    )
    if build == "success" and evidence.get("job_result") != "success":
        build = "infrastructure"
    verdicts = {
        "build": build,
        "scope": evidence.get("scope") if evidence.get("scope") in {"success", "failure"} else "infrastructure",
        "bump_guard": evidence.get("bump_guard")
        if evidence.get("bump_guard") in {"success", "failure"}
        else "infrastructure",
        "publication": "infrastructure" if requires_publication(request, policy) else "not_required",
    }
    if evidence.get("scope_rejected") == "1" and evidence.get("scope") == "failure":
        verdicts["scope"] = "failure"
    elif evidence.get("scope_complete") != "1" or evidence.get("size_complete") != "1":
        verdicts["scope"] = "infrastructure"
    if evidence.get("pins_known") != "1" or evidence.get("bump_complete") != "1":
        verdicts["bump_guard"] = "infrastructure"
    if build == "success":
        if requires_publication(request, policy) and evidence.get("publication_staged") != "true":
            verdicts["publication"] = "infrastructure"
            staged = observed(evidence.get("publication_staged"))
            publication_warning(f"build staged no publication (publication_staged {staged})")
        else:
            try:
                verdicts["publication"] = publication_verdict(request, policy, context, reader)
            except (EvidenceUnavailable, ValueError, OSError) as error:
                verdicts["publication"] = "infrastructure"
                publication_warning(f"{type(error).__name__}: {error}")
    return make_result(
        request, policy, context, tested_commit=tested_commit, tested_tree=tested_tree, verdicts=verdicts
    )


def context_from_environment(env):
    names = {
        "event_name": "GITHUB_EVENT_NAME",
        "action": "CI_SOURCE_EVENT_ACTION",
        "repository": "GITHUB_REPOSITORY",
        "repository_id": "GITHUB_REPOSITORY_ID",
        "workflow_sha": "GITHUB_WORKFLOW_SHA",
        "workflow_ref": "GITHUB_WORKFLOW_REF",
        "harness_repository": "CI_SOURCE_HARNESS_REPOSITORY",
        "harness_sha": "CI_SOURCE_HARNESS_SHA",
        "harness_ref": "CI_SOURCE_HARNESS_REF",
        "harness_file": "CI_SOURCE_HARNESS_FILE",
    }
    context = {key: env.get(name) for key, name in names.items()}
    if "CI_SOURCE_PUBLISHER_RUNNER" in env:
        context["publisher_runner"] = json.loads(env["CI_SOURCE_PUBLISHER_RUNNER"])
    for key, name in (("run_id", "GITHUB_RUN_ID"), ("attempt", "GITHUB_RUN_ATTEMPT")):
        value = env.get(name)
        if (
            not isinstance(value, str)
            or not value.isascii()
            or not value.isdecimal()
            or value.startswith("0")
            or len(value) > 19
        ):
            raise ValueError("missing trusted workflow run identity")
        context[key] = int(value)
    return context


def publish_statuses(request, policy, context, result, *, writer):
    """The isolated trusted finalizer reports its exact candidate to GitHub protection."""
    tested = result.get("tested") or {}
    expected = make_result(
        request,
        policy,
        context,
        tested_commit=tested.get("commit"),
        tested_tree=tested.get("tree"),
        verdicts=result["verdicts"],
    )
    if result != expected:
        raise ValueError("status result differs from the exact finalizer request or producer")
    # A successful build includes its isolated cache publication. Never give
    # GitHub a green build while the result still reports missing outputs.
    complete = all(value in {"success", "not_required"} for value in result["verdicts"].values())
    for name, context_name in (("build", "build"), ("bump_guard", "bump-guard")):
        verdict = result["verdicts"][name]
        state = verdict if verdict in {"success", "failure"} else "error"
        if name == "build" and state == "success" and not complete:
            state = "error"
        writer.request(
            "POST",
            f"repos/{policy.execution.repository.name}/statuses/{request.head}",
            {
                "context": context_name,
                "state": state,
                "description": "Verified exact source-candidate CI result",
                "target_url": f"https://github.com/{policy.execution.repository.name}/actions/runs/{context['run_id']}",
            },
            idempotent=True,
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=(
            "bootstrap",
            "resolve",
            "fetch",
            "toolchain",
            "member-policy",
            "bump-policy",
            "finalize",
        ),
    )
    parser.add_argument("--policy", required=True)
    parser.add_argument("--configuration", required=True)
    parser.add_argument("--event", default=os.environ.get("GITHUB_EVENT_PATH"))
    parser.add_argument("--store")
    parser.add_argument("--workspace")
    parser.add_argument("--output", required=True)
    parser.add_argument("--github-output")
    parser.add_argument("--github-env")
    parser.add_argument("--scripts")
    parser.add_argument("--policy-dir")
    parser.add_argument("--toolchain-output")
    parser.add_argument("--checkout")
    parser.add_argument("--evidence")
    parser.add_argument("--revision")
    parser.add_argument("--artifact-name")
    parser.add_argument("--lean-root")
    parser.add_argument("--roadmap-dir")
    parser.add_argument("--base-dir")
    parser.add_argument("--mergebase-dir")
    parser.add_argument("--members-file")
    parser.add_argument("--members-output")
    parser.add_argument("--receipt-output")
    parser.add_argument("--publish-statuses", action="store_true")
    args = parser.parse_args(argv)
    if args.publish_statuses and (
        args.command != "finalize" or os.environ.get("TAUCETI_GITHUB_WRITE_ROLE") != "ci-status-app"
    ):
        parser.error("candidate statuses require the isolated finalizer's configured CI status App")
    args.configuration = str(source_configuration_path(args.configuration))
    context = context_from_environment(os.environ)
    request, policy = load_request(
        args.policy,
        args.configuration,
        args.event,
        context,
        harness_file=".github/workflows/publish-lake-cache.yml"
        if args.command == "toolchain"
        else ".github/workflows/pr-build.yml",
    )
    # Only the independently provisioned native read credential is used here.
    token = os.environ.get("CI_SOURCE_READ_TOKEN") or None
    if request.member_manifest is not None:
        if args.command == "resolve":
            if not args.members_output:
                parser.error("retained membership resolution requires --members-output")
            request, raw = retained_members(request, policy, context, token=token)
            with open(args.members_output, "xb") as output:
                output.write(raw)
        elif args.command in {"fetch", "member-policy"}:
            if not args.members_file:
                parser.error("this operation requires verified --members-file")
            with open(args.members_file, "rb") as source:
                raw = source.read(MAX_MEMBER_MANIFEST_BYTES + 1)
            request = request.bind_members(raw, policy=policy)
    if args.command == "bootstrap":
        if not args.scripts:
            parser.error("bootstrap requires --scripts")
        result = bootstrap(request, policy, context, args.configuration, args.scripts, policy_dir=args.policy_dir)
        if args.lean_root != result["TAUCETI_LEAN_ROOT"] or args.roadmap_dir != result["TAUCETI_ROADMAP_DIR"]:
            raise ValueError("workflow library/roadmap inputs differ from trusted project")
        if args.receipt_output:
            with open(args.receipt_output, "xb") as output:
                output.write(canonical(make_receipt(request, policy, context)))
    elif args.command == "resolve":
        if not args.store:
            parser.error("resolve requires --store")
        result = resolve(request, policy, context, args.store, token=token)
    elif args.command == "fetch":
        if not args.workspace:
            parser.error("fetch requires --workspace")
        result = fetch(request, policy, context, args.workspace, token=token)
    elif args.command == "toolchain":
        if not args.store or not args.toolchain_output:
            parser.error("toolchain requires --store and --toolchain-output")
        if args.revision != request.head or args.artifact_name != "lake-cache-staging-" + request.head:
            raise ValueError("publisher revision or staged artifact differs from source request")
        raw = toolchain_pin(request, policy, context, args.store, token=token)
        Path(args.toolchain_output).write_bytes(raw)
        result = {"head": request.head, "tree": request.tree, "toolchain": raw.decode().strip()}
    elif args.command == "member-policy":
        if not args.workspace:
            parser.error("member-policy requires --workspace")
        read = None
        if os.environ.get("GH_READ_TOKEN") and policy.execution.repository.forge == GITHUB:
            evidence = GitHubEvidence(policy, token=os.environ["GH_READ_TOKEN"], token_origin=GITHUB)
            prefix = f"repos/{policy.execution.repository.name}/"

            def read(path):
                # The execution credential reads only its own repository, the GitHub source.
                if not path.lower().startswith(prefix.lower()):
                    raise ValueError("large-refactor evidence is outside the execution repository")
                return evidence.get("/" + path[len(prefix):])

        result = member_size_policy(request, policy, context, args.workspace, read=read)
        from .assets.scripts import bors_observation

        # Admin scope approvals need the GitHub member source to be the execution repository, whose
        # permissions the execution credential reads, and the repository the queue's feed serves.
        if not (
            read is not None
            and policy.execution in policy.member_sources
            and bors_observation.REPO == policy.execution.repository.name
        ):
            # No approval can be read here, so restricted paths are definitively not approved.
            result["SOURCE_SCOPE_REFUSED"] = "1"
        else:

            def approvals():
                # The queue's fixed-authority feed, the one the GitHub batch route reads.
                return bors_observation.observation(branch=policy.base_branch).get("scope_approvals")

            def administrator(actor_id):
                from urllib.parse import quote

                login = evidence.user_login(actor_id)
                permission = read(f"{prefix}collaborators/{quote(login, safe='')}/permission")
                if not isinstance(permission, dict):
                    raise ValueError("unreadable collaborator permission")
                return (permission.get("role_name") or permission.get("permission")) == "admin" and (
                    permission.get("user") or {}
                ).get("id") == actor_id

            try:
                approval = member_scope_approval(
                    request,
                    policy,
                    context,
                    args.workspace,
                    approvals=approvals,
                    administrator=administrator,
                    lean_root=args.lean_root or "TauCeti",
                )
            except (OSError, ValueError, subprocess.SubprocessError, EvidenceUnavailable) as error:
                print(f"::warning::restricted path approvals cannot be checked now: {type(error).__name__}")
                approval = {"SOURCE_SCOPE_APPROVAL_UNAVAILABLE": "1"}
            result.update(approval)
    elif args.command == "bump-policy":
        if not args.base_dir or not args.mergebase_dir or not args.checkout:
            parser.error("bump-policy requires --base-dir, --mergebase-dir and --checkout")
        result = bump_policy(
            request, policy, context, args.configuration, args.base_dir, args.mergebase_dir, args.checkout
        )
    else:
        if not args.evidence:
            parser.error("finalize requires --evidence")
        evidence = read_json(Path(args.evidence).read_bytes())
        reader = GitHubEvidence(
            policy, token=os.environ.get("GH_READ_TOKEN") or os.environ.get("GH_TOKEN"), token_origin=GITHUB
        )
        result = finalize(request, policy, context, evidence, reader=reader)
    Path(args.output).write_text(json.dumps(result, sort_keys=True) + "\n")
    if args.github_output and args.command == "resolve":
        with open(args.github_output, "a") as output:
            output.write(
                f"num=source-batch\nsha={request.head}\nbase_ref={request.base}\nbase_sha={request.base}\nmergebase={request.base}\nstatus_sha={request.head}\nrepo={policy.source.repository.name}\nauthor=\n"
            )
    if args.github_output and args.command == "bootstrap" and args.receipt_output:
        with open(args.github_output, "a") as output:
            output.write(
                f"request-artifact-name={receipt_artifact_name(request, context['run_id'], context['attempt'])}\n"
            )
    if args.github_env:
        with open(args.github_env, "a") as output:
            if args.command in {"bootstrap", "member-policy", "bump-policy"}:
                for key, value in result.items():
                    if args.command == "member-policy" and key == "rejected_members":
                        continue  # machine-readable evidence stays in the output file and log lines
                    if not isinstance(value, str) or "\n" in value or "\r" in value:
                        raise ValueError("invalid workflow environment setting")
                    output.write(f"{key}={value}\n")
            elif args.command == "resolve":
                output.write("MERGEBASE_EXACT=1\n")
            elif args.command == "fetch":
                output.write(f"CI_SOURCE_OBJECTS={Path(result['store']) / 'objects'}\n")
            elif args.command == "toolchain":
                project = load(args.configuration)
                cache = project.service("cache")
                for name, value in (
                    ("TAUCETI_CACHE_REPOSITORY", policy.execution.repository.name),
                    ("TAUCETI_CACHE_ARTIFACT_URL", cache.get("artifact_url", "")),
                    ("TAUCETI_CACHE_REVISION_URL", cache.get("revision_url", "")),
                ):
                    if not isinstance(value, str) or "\n" in value or "\r" in value:
                        raise ValueError("invalid public cache configuration")
                    output.write(f"{name}={value}\n")
    if args.command == "finalize":
        if args.github_output:
            with open(args.github_output, "a") as output:
                output.write(f"artifact-name={artifact_name(request, context['run_id'], context['attempt'])}\n")
        if args.publish_statuses:
            try:
                publish_statuses(
                    request,
                    policy,
                    context,
                    result,
                    writer=GitHub(source_status_target=(policy.execution.repository.name, request.head)),
                )
            except (APIError, Deferred, OSError):
                # Retain a truthful retryable result rather than a green artifact
                # in a failed run, which would require manual reconciliation.
                result["verdicts"]["publication"] = "infrastructure"
                Path(args.output).write_text(json.dumps(result, sort_keys=True) + "\n")
                print("::warning::source candidate status publication unavailable; retaining infrastructure result")
        if all(value in {"success", "not_required"} for value in result["verdicts"].values()):
            return 0
        verdicts = ", ".join(f"{key}={observed(value)}" for key, value in sorted(result["verdicts"].items()))
        print(f"::warning::source candidate finalize verdicts: {verdicts}", flush=True)
        return 1
    if args.command == "member-policy" and any(
        result.get(flag) == "1"
        for flag in ("TOO_LARGE", "DIFF_UNKNOWN", "NEWFILE_TOO_LONG", "CONTENT_FORBIDDEN",
                     "SOURCE_MEMBER_POLICY_REJECTED")
    ):
        print("::error::source member review-size policy rejected this candidate; inspect source-member-policy.json")
        return 1
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (
        ValueError,
        OSError,
        ForgeError,
        EvidenceUnavailable,
        APIError,
        Deferred,
        subprocess.SubprocessError,
    ) as error:
        # Remote/API exceptions are already scrubbed; avoid replaying Git stderr
        # or attacker-controlled JSON into GitHub workflow command syntax.
        raise SystemExit(f"source candidate {type(error).__name__}") from None
