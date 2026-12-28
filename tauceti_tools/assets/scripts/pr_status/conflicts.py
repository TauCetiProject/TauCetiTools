#!/usr/bin/env python3
"""Label a PR that has stopped merging into its base branch, and say so once.

A PR becomes conflicted because the BASE moved, not because its author did
anything, which makes it the one transition nothing else here can see. Every other
trigger in this repository is scoped to the PR -- `pull_request_target`, a
`pr-build` / `Review` `workflow_run`, an `issue_comment` -- and the base moving
fires none of them. So a PR could pick up a conflict and nothing anywhere said so:
`housekeeping.py` only retires PRs that are blocking under review, so a conflicted-but-approved PR was reaped by nothing
either. It rotted silently.

The `merge-conflict` label is deliberately NOT part of the mutually-exclusive set
`labels.py` maintains, and nothing else reads or writes it. Conflict is orthogonal
to where a PR sits in the pipeline: a PR can be awaiting review AND conflicting,
and saying both is more useful than having one hide the other. Keeping them apart
preserves a visible conflict signal alongside the lifecycle label.

THE LABEL IS THE STATE. Whether an episode is open is just "is the label on the
PR", so there is no marker to parse and no way to fail to recognise our own
bookkeeping; a wrong label self-heals on the next run. It also makes the problem
measurable without anything extra, because GitHub timestamps label changes:
`labeled merge-conflict` -> `unlabeled merge-conflict` in the PR timeline is the
observed episode, recorded by GitHub rather than self-reported.

Two ordering decisions carry the weight, and both are deliberate:

  * **The comment is posted BEFORE the label.** The label is what suppresses a
    repeat, so adding it first means a comment that then fails is never retried --
    the notice is lost silently, which is the one failure this module cannot have.
    Commenting first fails the other way: a label write that fails after a
    successful comment costs a duplicate comment next run. A duplicate is
    annoying; a lost notification defeats the purpose.
  * **UNKNOWN is skipped per PR, never per run.** GitHub computes `mergeable`
    lazily, so a read taken just after the base moved answers UNKNOWN and only
    schedules the merge. Those PRs are re-read a few times; any that stay unknown
    are LEFT EXACTLY AS THEY ARE -- not labelled, not cleared -- while every PR
    whose state we do know is still processed. A PR whose head has diverged from
    its branch tip can sit at `mergeable: null` indefinitely, and one such PR must
    not be able to stop the others being labelled.

A PR carrying a hold label is left entirely alone, not labelled-but-silent. The
label means "the author has been told", and labelling without commenting would
break that: once the hold came off, the label would already claim the conflict was
handled and it would stay silent for good.

A merge queue member (`bors-staging`) is left alone the same way. The queue lands
the head it accepted and resolves conflicts with the base itself, so telling the
author to push would ask for commits that never land. If the queue hands the PR
back, it removes its label, and the next run announces the conflict.

Only OPEN PRs are read, so a PR closed while labelled keeps the label. That is
accurate -- it was conflicting when it closed -- but it means a timeline has no
closing event for that episode, which anyone measuring should allow for.

Usage:
    conflicts.py sweep [--dry-run]

Environment:
    GH_REPO                   default "TauCetiProject/TauCeti"
    GH_TOKEN / GITHUB_TOKEN   used by `gh` (needs issues:write)

Only python3's standard library and an authenticated `gh` CLI are required.
"""

import json
import os
import subprocess
import sys
import time

import core
import import_index
import stale_imports

REPO = core.REPO
LABEL = "merge-conflict"
LABEL_COLOR = "b60205"
LABEL_DESCRIPTION = "No longer merges cleanly into its base branch; needs a rebase"

# How many times to re-read the PRs GitHub answered UNKNOWN for, and how long to
# wait between rounds. The first read is what SCHEDULES the merge, so there is
# always at least one re-read; the busiest moment is just after a push to the base,
# when every open PR needs recomputing at once.
UNKNOWN_ROUNDS = 4
UNKNOWN_WAIT_SECONDS = 10.0

# A PR carrying one of these is parked on purpose.
HOLD_LABELS = {"keep", "hold", "wip", "human", "do-not-close", "blocked"}

COMMENT = """\
⚠️ This PR no longer merges into `{base}`. Rebase it onto current `{base}` \
(or merge `{base}` into it) and push — nothing downstream can make progress until \
then, since a green build and an approving review on this head still cannot merge.

Do check what the conflict actually is before resolving it mechanically. If \
`{base}` has since landed its own version of something this PR adds, part of it \
may be superseded, and the right answer is to drop that part — or close the PR — \
rather than to reconcile the text. That is an authoring decision."""

OPEN_PRS_QUERY = """
query($owner:String!, $name:String!, $cursor:String) {
  repository(owner:$owner, name:$name) {
    pullRequests(states:OPEN, first:100, after:$cursor,
                 orderBy:{field:CREATED_AT, direction:ASC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number mergeable baseRefName baseRefOid headRefOid isDraft
        author { login } headRepositoryOwner { login }
        labels(first:100) { nodes { name } }
      }
    }
  }
}
"""


def log(message):
    print(message, flush=True)


def _gh(args):
    result = subprocess.run(["gh", *args], capture_output=True, text=True)
    if result.returncode != 0:
        # Summarise the command rather than echoing it: a failing comment would
        # otherwise reprint the whole comment body into the log, once per PR.
        shown = " ".join(a.split("=", 1)[0] if a.startswith("-f") or "=" in a else a
                         for a in args)
        raise RuntimeError(f"gh {shown} failed: {result.stderr.strip()}")
    return result.stdout


def open_prs():
    """Every open PR as {number, conflicting, base, labels}, in one query per 100.

    `conflicting` is GitHub's CONFLICTING / MERGEABLE / UNKNOWN normalised to
    True / False / None. None means "not computed", never "no conflict".
    """
    owner, _, name = REPO.partition("/")
    rows, cursor = [], None
    while True:
        args = ["api", "graphql", "-f", f"query={OPEN_PRS_QUERY}",
                "-f", f"owner={owner}", "-f", f"name={name}"]
        if cursor:
            args += ["-f", f"cursor={cursor}"]
        page = json.loads(_gh(args))
        if page.get("errors"):
            raise RuntimeError(f"GitHub GraphQL errors: {page['errors']}")
        block = page["data"]["repository"]["pullRequests"]
        rows += map(_row, block["nodes"])
        if not block["pageInfo"]["hasNextPage"]:
            return rows
        cursor = block["pageInfo"]["endCursor"]


def _row(node):
    row = {
        "number": node["number"],
        "conflicting": {"CONFLICTING": True, "MERGEABLE": False}.get(node.get("mergeable")),
        "base": node.get("baseRefName") or "the base branch",
        "labels": [l["name"] for l in (node.get("labels") or {}).get("nodes", [])],
    }
    if node.get("headRefOid") and node.get("baseRefOid"):
        row.update(head_oid=node["headRefOid"], base_oid=node["baseRefOid"], draft=node.get("isDraft", True))
        row.update(author=(node.get("author") or {}).get("login"),
                   owner=(node.get("headRepositoryOwner") or {}).get("login"))
    # The nested connection is not paginated. 100 is far past anything this
    # repo uses, but a PR that hit the cap could hide our own label from us
    # and be commented on twice, so say so rather than fail silently.
    if len(row["labels"]) >= 100:
        log(f"PR #{row['number']} reports 100 labels; the list may be "
            f"truncated and its {LABEL} state unreliable")
    return row


def prs_by_number(numbers):
    """The still-open PRs among `numbers`, as `open_prs` rows, in one query per 100."""
    owner, _, name = REPO.partition("/")
    numbers, rows = sorted(numbers), []
    for start in range(0, len(numbers), 100):
        fields = " ".join(
            f"pr{n}: pullRequest(number:{int(n)}) "
            "{ number state mergeable baseRefName baseRefOid headRefOid isDraft author { login } "
            "headRepositoryOwner { login } labels(first:100) { nodes { name } } }"
            for n in numbers[start:start + 100])
        query = f"query($owner:String!, $name:String!) {{ repository(owner:$owner, name:$name) {{ {fields} }} }}"
        page = json.loads(_gh(["api", "graphql", "-f", f"query={query}",
                               "-f", f"owner={owner}", "-f", f"name={name}"]))
        if page.get("errors"):
            raise RuntimeError(f"GitHub GraphQL errors: {page['errors']}")
        rows += [_row(node) for node in page["data"]["repository"].values()
                 if node and node.get("state") == "OPEN"]
    return rows


def resolve_unknowns(prs, sleep=time.sleep):
    """Re-read the PRs GitHub answered UNKNOWN for, in place.

    Whatever is still unknown afterwards keeps `conflicting = None`, and the caller
    leaves those PRs alone. Crucially this never abandons the run: a PR that is
    permanently unknown costs itself, not everyone after it.
    """
    for _ in range(UNKNOWN_ROUNDS - 1):
        pending = {pr["number"] for pr in prs if pr["conflicting"] is None}
        if not pending:
            return
        log(f"{len(pending)} PR(s) with mergeability not yet computed; re-reading")
        sleep(UNKNOWN_WAIT_SECONDS)
        try:
            fresh = {row["number"]: row for row in prs_by_number(pending)}
        except Exception as exc:
            # Giving up here would abandon every PR we DO know about, which is the
            # same run-wide failure this module exists to avoid.
            log(f"re-read failed ({exc}); continuing with what is already known")
            return
        for index, pr in enumerate(prs):
            row = fresh.get(pr["number"])
            # Replace the whole row: the PR may have gained a label or changed base
            # while we waited, and pairing fresh mergeability with stale labels is
            # how a PR gets commented on twice.
            if pr["conflicting"] is None and row and row["conflicting"] is not None:
                prs[index] = row
    still = sorted(pr["number"] for pr in prs if pr["conflicting"] is None)
    if still:
        log(f"mergeability still unknown for {still}; leaving them exactly as they are")


def ensure_label():
    """Make sure the label exists, or RAISE. Self-provisioning like labels.py.

    Raising matters more than it looks. The label is the episode state, so if it
    is missing every comment still goes out and every label write then fails,
    leaving no state behind -- and the next run comments the same PRs again. On a
    queue with sixteen conflicts that is sixteen duplicate comments per run. So an
    ambiguous probe is never read as "it is there": we try to create it anyway
    (creation is idempotent) and give up loudly if we still cannot confirm it,
    which stops the sweep before it comments on anything.
    """
    probe = subprocess.run(["gh", "api", f"/repos/{REPO}/labels/{LABEL}"],
                           capture_output=True, text=True)
    if probe.returncode == 0:
        return
    create = subprocess.run(
        ["gh", "api", "--method", "POST", f"/repos/{REPO}/labels",
         "-f", f"name={LABEL}", "-f", f"color={LABEL_COLOR}",
         "-f", f"description={LABEL_DESCRIPTION}"], capture_output=True, text=True)
    if create.returncode == 0:
        log(f"created the {LABEL} label")
        return
    if "already_exists" in create.stderr:
        return
    raise RuntimeError(
        f"cannot confirm the {LABEL} label exists, so not commenting on anything: "
        f"probe said {probe.stderr.strip()!r}; create said {create.stderr.strip()!r}")


def reconcile(pr, dry_run=False):
    """Bring one PR's label into line with its mergeability.

    Returns "labelled", "cleared", "unchanged", "parked", "queued" (a merge queue
    member), or "skipped" (mergeability unknown).
    """
    number, labelled = pr["number"], LABEL in pr["labels"]
    if pr["conflicting"] is None:
        return "skipped"
    if pr["conflicting"] == labelled:
        return "unchanged"
    if not pr["conflicting"]:
        log(f"PR #{number}: merges again; removing {LABEL}")
        if not dry_run:
            _gh(["api", "--method", "DELETE",
                 f"/repos/{REPO}/issues/{number}/labels/{LABEL}"])
        return "cleared"

    if core.QUEUE_LABEL in {name.lower() for name in pr["labels"]}:
        # The queue lands the head it accepted and resolves conflicts with the base itself, so
        # asking for a push here would ask for commits that never land. Left alone like a
        # parked PR: if the queue hands the PR back it removes its label, and the next run
        # announces a conflict that is then the author's to fix.
        log(f"PR #{number}: conflicts with {pr['base']}, but the merge queue holds it; leaving it")
        return "queued"
    if HOLD_LABELS.intersection(name.lower() for name in pr["labels"]):
        # Left entirely alone, not labelled-but-silent. The label means "we have
        # told the author"; labelling without commenting would break that, and the
        # conflict would then stay silent forever once the hold came off, because
        # the label already says it was handled.
        log(f"PR #{number}: conflicts with {pr['base']}, but is parked; leaving it")
        return "parked"
    log(f"PR #{number}: conflicts with {pr['base']}")
    if not dry_run:
        # Comment BEFORE labelling: the label is what suppresses a repeat, so a
        # comment that fails after it would never be retried. See the module docs.
        _gh(["api", "--method", "POST", f"/repos/{REPO}/issues/{number}/comments",
             "-f", f"body={COMMENT.format(base=pr['base'])}"])
        _gh(["api", "--method", "POST", f"/repos/{REPO}/issues/{number}/labels",
             "-f", f"labels[]={LABEL}"])
    return "labelled"


def import_candidate(pr):
    labels = {name.lower() for name in pr["labels"]}
    return (pr["base"] == "main" and pr["conflicting"] is False and not pr.get("draft", True)
            and pr.get("head_oid") and pr.get("base_oid") and len(labels) < 100
            and not labels.intersection(HOLD_LABELS | core.KEEP_LABELS | {core.QUEUE_LABEL}))


def repair_candidate(row):
    authors = os.environ.get("STALE_IMPORT_REPAIR_AUTHORS", "").lower().split(",")
    author = (row.get("author") or "").lower()
    labels = {name.lower() for name in row["labels"]}
    return (import_candidate(row) and bool(author) and author in {name.strip() for name in authors}
            and author == (row.get("owner") or "").lower()
            and not labels.intersection({"ready-to-merge", "dont-repair-in-queue", "self-tested", "merge-conflict"}))


def request_import_repair(row, body, path, queue):
    """Only the App requests a repair. The worker still decides whether it owns this head."""
    from import_status import owns_label

    from tauceti_tools.survey_facts import latest_import_request, rebase_heads

    number, head = row["number"], row["head_oid"]
    marker = f"<!--tauceti-import-repair:v1 {head}-->"
    pages = json.loads(_gh(["api", "--paginate", "--slurp", f"{path}?per_page=100"]))
    comments = [c for page in pages for c in page]

    def labelled(pr):
        return "needs-rebase" in {name.lower() for name in pr["labels"]}

    def unchanged():
        fresh = prs_by_number([number])
        return (queue.available(number, head)
                and len(fresh) == 1 and repair_candidate(fresh[0]) and labelled(fresh[0]) == labelled(row) and all(
            fresh[0][key] == row[key] for key in ("number", "head_oid", "base_oid", "author", "owner")))

    # Admission maintains needs-rebase for the entire history of ordinary
    # recovery heads. It could remove an import label even for a newer head.
    if rebase_heads(comments) or any(
        (c.get("user") or {}).get("login") in {"tauceti-review-bot[bot]", "tau-ceti-bors[bot]", "tauceti-queue[bot]"}
        and "<!--tauceti-merge-stalled:" in (c.get("body") or "") for c in comments
    ):
        return labelled(row)  # only fall back to advice if admission has already cleared its label
    prior = latest_import_request(comments)
    if labelled(row) and (not prior or not owns_label(number, head, REPO)):
        return  # do not take over a manual or unrelated recovery label
    base = f"<!--tauceti-import-base:v1 {row['base_oid']}-->"
    request = (f"Merge-queue recovery for head `{head[:7]}`: stale import after a clean merge.\n\n"
               f"{body}\n{marker}\n{base}")
    if prior == head:
        # If main moved, refresh the existing request only after another live scan.
        if not labelled(row) and not owns_label(number, head, REPO, retry=True):
            return  # explicit removal or missing history, not an interrupted label write
        current = next(c for c in reversed(comments) if latest_import_request([c]))
        if base not in current["body"].splitlines():
            if not unchanged():
                return
            _gh(["api", "--method", "PATCH", f"/repos/{REPO}/issues/comments/{int(current['id'])}",
                 "-f", f"body={request}"])
    elif unchanged():
        _gh(["api", "--method", "POST", path, "-f", f"body={request}"])
    else:
        return
    if not labelled(row) and unchanged():
        _gh(["api", "--method", "POST", f"/repos/{REPO}/issues/{number}/labels", "-f", "labels[]=needs-rebase"])


def warn_stale_imports(prs, dry_run):
    """Advisory unless the project has enabled repair for this worker-owned branch."""
    run = int(os.environ.get("GITHUB_RUN_NUMBER", "0"))
    candidates = [p for p in prs if import_candidate(p)]
    try:
        rows = import_index.select(candidates, run, opened=prs)
    except Exception:
        log("Import priority hints unavailable; using the rotating window")
        rows = stale_imports.window(candidates, run)
    findings = stale_imports.scan(rows)
    if not findings:
        return
    # Only the serialized App workflow can post these notices. An operator's
    # local token would produce a different author and defeat deduplication.
    repo, _, workflow = os.environ.get("GITHUB_WORKFLOW_REF", "").partition("/.github/workflows/")
    if repo.casefold() != stale_imports.REPO or workflow != "merge-conflicts.yml@refs/heads/main":
        dry_run = True
    originals = {p["number"]: p for p in rows}
    queue = None
    reads = 0
    for number, gaps in findings.items():
        try:
            row = originals[number]
            head = row["head_oid"]
            marker = f"<!--tauceti-stale-imports:v1 {head}-->"
            path = f"/repos/{REPO}/issues/{number}/comments"
            lines = "\n".join(f"- `{source}` imports `{module}`" for source, module in gaps[:5])
            body = (f"The test merge of `{head[:7]}` with `main` (`{row['base_oid'][:7]}`) "
                    "is missing a module present on this branch. Please check for a move or "
                    f"deletion on `main` and update the import if needed.\n\n{lines}\n\n{marker}")
            log(f"PR #{number}: missing imports at {head[:7]}: {lines}")
            if dry_run:
                continue
            if repair_candidate(row):
                if queue is None or (0 < queue.expires <= time.monotonic() and reads < 3):
                    from tauceti_tools.queue_guard import snapshot
                    queue = snapshot()
                    reads += 1
                if queue.available(number, head):
                    if request_import_repair(row, body, path, queue) is not False:
                        continue
                elif number in queue.occupied:
                    continue
                else:
                    log(f"PR #{number}: queue unconfirmed; advisory only")
            previous = _gh(["api", "--paginate", f"{path}?per_page=100", "--jq",
                            '.[] | select(.user.login == "tauceti-review-bot[bot]") | .body'])
            if marker in previous.splitlines():
                continue
            # A push, a base move, closure, hold or queue admission can race the scan.
            fresh = prs_by_number([number])
            if not fresh or not import_candidate(fresh[0]) or any(
                    fresh[0][key] != row[key] for key in ("head_oid", "base_oid")):
                continue
            _gh(["api", "--method", "POST", path, "-f", f"body={body}"])
        except Exception as exc:
            log(f"PR #{number}: could not check or post import notice: {exc}")


def sweep(dry_run=False, sleep=time.sleep):
    """Reconcile every open PR. Returns the number of failures."""
    prs = open_prs()
    resolve_unknowns(prs, sleep=sleep)
    known = [pr for pr in prs if pr["conflicting"] is not None]
    log(f"{len(prs)} open PR(s); {sum(1 for p in known if p['conflicting'])} conflicting, "
        f"{len(prs) - len(known)} not computable this run")
    if not dry_run and any(p["conflicting"] for p in known):
        ensure_label()

    failures = 0
    for pr in known:
        try:
            reconcile(pr, dry_run=dry_run)
        except Exception as exc:
            # One PR failing must not cost the rest their label, which is exactly
            # the starvation this module exists to avoid.
            log(f"PR #{pr['number']}: {exc}")
            failures += 1
    if REPO.casefold() == stale_imports.REPO:
        try:
            warn_stale_imports(prs, dry_run)
        except Exception as exc:
            # A missing test merge or unavailable Git remote must not break label reconciliation.
            log(f"skipping import notices this run: {exc}")
    return failures


def main(argv):
    if len(argv) < 2 or argv[1] != "sweep":
        print(__doc__)
        return 2
    failures = sweep(dry_run="--dry-run" in argv[2:])
    if failures:
        log(f"conflict sweep: {failures} PR(s) failed")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
