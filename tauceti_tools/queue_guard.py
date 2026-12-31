"""Short-lived read fence for author-side import repairs. Never grants branch ownership."""

import json
import re
import subprocess
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone

REPO = "TauCetiProject/TauCeti"
STATUS = "https://queue.taucetiproject.org/status"
ACTIVE = "https://bors.taucetiproject.org/repositories/1/active-batches?base=main"
LIMIT = 8 * 1024 * 1024
TTL = 15


def _read(url):
    request = urllib.request.Request(url, headers={
        "Cache-Control": "no-cache",
        "User-Agent": "TauCetiTools/1.0 (+https://github.com/TauCetiProject/TauCetiTools)",
    })
    with urllib.request.urlopen(request, timeout=5) as response:
        if response.geturl() != url or response.status != 200:
            raise ValueError("unexpected queue response")
        raw = response.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError("queue response too large")
    return json.loads(raw)


def _number(value):
    if type(value) is not int or value < 1:
        raise ValueError("invalid queue number")
    return value


def _list(values):
    if not isinstance(values, list):
        raise ValueError("incomplete queue list")
    return values


def _members(status, active):
    if (status["schema"] != "tauceti-queue.status/v1" or status["repository"] != REPO
            or status["canonical_branch"] != "main" or status["service"]["controller"] != "running"
            or status.get("snapshot", False) is not False or status.get("stale_seconds") is not None
            or active["schema"] != "tauceti-bors.observation/v1" or active["repo"] != REPO
            or active["base"] != "main" or active["requested_batch"] is not None
            or _list(active["held"])):
        raise ValueError("unexpected queue state")
    generated = datetime.fromisoformat(status["generated_at"].replace("Z", "+00:00"))
    observed = datetime.fromisoformat(active["handoff"]["observed_at"].replace("Z", "+00:00"))
    now = datetime.now(timezone.utc)
    if observed < generated or not all(-10 <= (now - stamp).total_seconds() <= 60 for stamp in (generated, observed)):
        raise ValueError("stale queue status")
    waiting = status["waiting"]
    inputs = _list(waiting["inputs"])
    if type(waiting["count"]) is not int or waiting["count"] != len(inputs):
        raise ValueError("incomplete waiting list")
    # Blocking a colliding Forgejo number is preferable to missing a mixed-source admission.
    # Older controllers omit reserved inputs during insertion. Require the
    # explicit set rather than inferring availability in that gap.
    numbers = {_number(n) for n in _list(status["pending_input_numbers"])}
    if not numbers.issuperset(_number(item["number"]) for item in inputs):
        raise ValueError("inconsistent pending inputs")
    # Urgent requests bypass normal waiting. An emergency batch can also
    # precede its first member, in which case ownership is not yet known.
    emergency = status["emergency"]
    numbers.update(_number(item["number"]) for item in _list(emergency["queued"]))
    if emergency["batch"] is not None:
        numbers.add(_number(emergency["batch"]["number"]))
    # A running Bors head at cutover is not in this controller's batches.
    external = status["external_head"]
    if external is not None and external["state"] not in ("landed", "released"):
        raise ValueError("external queue handoff not complete")
    batches = _list(active["batches"])
    ids = [_number(batch["id"]) for batch in batches]
    opened = _list(status["open_batches"])
    expected = [_number(b["id"]) for b in opened]
    first = status["open_batch"]
    if (first is not None) != bool(opened) or (opened and (
            _number(first["id"]) != expected[0] or first["size"] != opened[0]["size"])):
        raise ValueError("inconsistent open batch")
    if status["head"] is not None:
        expected.append(_number(status["head"]["id"]))
    # Membership can change without a new batch ID. Keep both observations.
    # Only status includes Forgejo members, so its sizes need not match Bors.
    for detail in (status["head"], first):
        if detail is not None:
            members = _list(detail["members"])
            if type(detail["size"]) is not int or detail["size"] != len(members):
                raise ValueError("incomplete batch detail")
            numbers.update(_number(m["number"]) for m in members)
    if sorted(ids) != sorted(expected) or ids != _list(active["batch_ids"]) or len(set(ids)) != len(ids):
        raise ValueError("queue moved during read")
    for batch in batches:
        if batch["base"] != "main":
            raise ValueError("unexpected batch branch")
        numbers.update(_number(m["pr"]) for m in _list(batch["members"]))
    return numbers


@dataclass(frozen=True)
class Snapshot:
    occupied: frozenset
    expires: float

    def available(self, number, head):
        return (time.monotonic() < self.expires and type(number) is int and number > 0
                and number not in self.occupied and isinstance(head, str)
                and re.fullmatch("[0-9a-f]{40}", head) is not None)


def snapshot():
    expires = time.monotonic() + TTL
    try:
        # Read waiting first so movement from waiting into a batch cannot slip between reads.
        return Snapshot(frozenset(_members(_read(STATUS), _read(ACTIVE))), expires)
    except Exception:
        return Snapshot(frozenset(), 0)


def available(number, head):
    """Worker callers must take a new snapshot immediately before publishing."""
    return snapshot().available(number, head)


_QUERY = """query($owner:String!, $name:String!, $number:Int!) {
  repository(owner:$owner, name:$name) { pullRequest(number:$number) {
    number state isDraft headRefOid baseRefName baseRefOid mergeable
    commits(last:1) { nodes { commit { oid status { contexts { context state } } } } }
    labels(first:100) { nodes { name } pageInfo { hasNextPage } }
    timelineItems(last:100, itemTypes:[LABELED_EVENT,UNLABELED_EVENT,ISSUE_COMMENT]) {
      nodes {
        __typename
        ... on LabeledEvent { label { name } actor { __typename login } }
        ... on UnlabeledEvent { label { name } }
        ... on IssueComment { body author { __typename login } }
      }
    }
  } }
  rateLimit { cost remaining resetAt }
}"""


def _rest_login(actor):
    if actor and actor.get("__typename") == "Bot":
        return actor["login"] + "[bot]"
    return None


def label_state(pr, number, head, *, clearing=False, retry=False, worker_base=None):
    """Match the current label episode, ignoring comments before any explicit removal."""
    from .survey_facts import deprecation_repair_finished, latest_import_request

    if not (pr and pr["number"] == number and pr["state"] == "OPEN" and not pr["isDraft"]
            and pr["headRefOid"] == head and pr["baseRefName"] == "main" and pr["mergeable"] == "MERGEABLE"
            and not pr["labels"]["pageInfo"]["hasNextPage"]):
        return False
    labels = {row["name"].lower() for row in pr["labels"]["nodes"]}
    if ("needs-rebase" in labels) == retry or labels & (
        {"keep", "hold", "wip", "human", "on-hold", "do-not-close", "bors-staging",
         "blocked", "merge-conflict", "dont-repair-in-queue"}
    ):
        return False
    if not clearing and labels & {"ready-to-merge", "self-tested"}:
        return False
    if clearing:
        # A shared status snapshot may predate a rerun on this same head.
        commits = pr["commits"]["nodes"]
        if len(commits) != 1 or commits[0]["commit"]["oid"] != head:
            return False
        contexts = (commits[0]["commit"]["status"] or {}).get("contexts", [])
        states = {c["context"]: c["state"] for c in contexts}
        if not all(states.get(k) == "SUCCESS" for k in ("build", "scope", "bump-guard")):
            return False
    comments = []
    owned = False
    for event in pr["timelineItems"]["nodes"]:
        if not event:
            return False
        if event["__typename"] == "IssueComment":
            comments.append(dict(body=event["body"], user=dict(login=_rest_login(event["author"]))))
        elif (event.get("label") or {}).get("name", "").lower() == "needs-rebase":
            if event["__typename"] == "UnlabeledEvent":
                comments.clear()
                owned = False
            else:
                if retry:
                    comments.clear()
                owned = (_rest_login(event["actor"]) == "tauceti-review-bot[bot]"
                         and (bool(latest_import_request(comments))
                              or (clearing and deprecation_repair_finished(comments, head))))
    latest = latest_import_request(comments)
    if retry:
        return latest == head and not owned
    if clearing:
        return owned and deprecation_repair_finished(comments, head)
    if worker_base is not None:
        return (owned and pr["baseRefOid"] == worker_base
                and latest_import_request(comments, base=worker_base) == head)
    return owned and bool(latest)


def owns_label(number, head, base):
    """Independently verify the label issuer from the worker just before acting."""
    try:
        raw = subprocess.check_output(
            ["gh", "api", "--hostname", "github.com", "graphql", "-f", "query=" + _QUERY,
             "-f", "owner=TauCetiProject", "-f", "name=TauCeti", "-F", f"number={number}"],
            timeout=15, stderr=subprocess.DEVNULL)
        result = json.loads(raw)
        return not result.get("errors") and label_state(
            result["data"]["repository"]["pullRequest"], number, head, worker_base=base)
    except Exception:
        return False
