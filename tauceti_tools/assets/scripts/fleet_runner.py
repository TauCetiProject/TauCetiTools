#!/usr/bin/env python3
"""Existing runner picker: ordered fleet placement and observed cloud capacity."""

import hashlib
import json
import math
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

try:
    import tomllib
except ImportError:
    import tomli as tomllib

LABELS = {"self-hosted", "linux", "x64", "tauceti-fleet"}


def inventory(pages):
    """Reject partial or inconsistent runner inventories before using capacity."""
    found, total = [], None
    for page in pages:
        if type(page.get("total_count")) is not int or not isinstance(page.get("runners"), list):
            raise ValueError("invalid runner inventory")
        if total is not None and total != page["total_count"]:
            raise ValueError("runner inventory changed between pages")
        total = page["total_count"]
        found.extend(page["runners"])
    if total is None or len(found) != total:
        raise ValueError("incomplete runner inventory")
    return found


def ranked_runners(pages, *, kind, machines, reserved=(), allow_busy=False):
    """Extend the existing picker with ordered, class-safe machine candidates.

    Hosts advertise capacity through registered runners and their class labels.
    Busy runners and instances already targeted by queued jobs are unavailable.
    """
    if kind not in ("pr", "staging"):
        raise ValueError("unknown CI job class")
    found = inventory(pages)
    ids = [r.get("id") for r in found]
    if any(type(i) is not int or i <= 0 for i in ids) or len(set(ids)) != len(ids):
        raise ValueError("ambiguous runner identities")
    reserved = set(reserved)
    result, seen = [], set()
    for machine in machines:
        identity = machine["machine_id"]
        if not re.fullmatch(r"[a-f0-9]{32}", identity) or identity in seen:
            raise ValueError("invalid or duplicate machine identity")
        seen.add(identity)
        ready = []
        for runner in found:
            labels = {str(label.get("name", "")).lower() for label in runner.get("labels", [])}
            instances = [label for label in labels if re.fullmatch(r"fleet-instance-[a-f0-9]{16}", label)]
            identities = [label for label in labels if re.fullmatch(r"fleet-[a-f0-9]{32}", label)]
            required = {"self-hosted", "linux", "x64", "fleet-" + identity, "tauceti-fleet-" + kind}
            if (runner.get("status") == "online" and (runner.get("busy") is False or allow_busy and runner.get("busy") is True)
                    and runner["id"] not in reserved and required <= labels and len(instances) == 1 and len(identities) == 1):
                ready.append(dict(machine=machine["name"], machine_id=identity, runner_id=runner["id"],
                                  staging_only=kind == "staging" and "tauceti-fleet-pr" not in labels,
                                  labels=sorted(required | {instances[0]})))
        result.extend(sorted(ready, key=lambda r: (not r["staging_only"], r["runner_id"])))
    return result


def choose(pages, *, enabled, attempt):
    """Prefer an idle matching runner only for enabled first attempts.

    Pages must form a complete, consistently sized runner-group inventory.
    Disabled routing, retries, or incomplete observations return False so the
    caller retains GitHub-hosted capacity. This function reserves no runner capacity.
    """
    if not enabled or attempt != 1:
        return False
    try:
        found = inventory(pages)
    except ValueError:
        return False
    return any(
        r.get("status") == "online"
        and r.get("busy") is False
        and LABELS
        <= {str(label.get("name", "")).lower() for label in r.get("labels", [])}
        for r in found
    )


def legacy_main():
    selected = False
    try:
        attempt = int(os.environ["GITHUB_RUN_ATTEMPT"])
        enabled = os.environ.get("FLEET_CI_ENABLED") == "true"
        token = os.environ.get("FLEET_READ_TOKEN", "")
        group = int(os.environ.get("FLEET_RUNNER_GROUP_ID") or "0")
        pages = []
        if enabled and attempt == 1 and token and group > 0:
            for page in range(1, 21):
                request = urllib.request.Request(
                    f"https://api.github.com/orgs/TauCetiProject/actions/runner-groups/{group}/runners?per_page=100&page={page}",
                    headers={
                        "Authorization": "Bearer " + token,
                        "Accept": "application/vnd.github+json",
                        "User-Agent": "TauCetiFleetPicker/1.0",
                    },
                )
                with urllib.request.urlopen(request, timeout=10) as response:
                    raw = response.read(2 * 1024 * 1024 + 1)
                if len(raw) > 2 * 1024 * 1024:
                    raise ValueError("runner inventory exceeds bound")
                data = json.loads(raw)
                pages.append(data)
                if sum(len(p["runners"]) for p in pages) >= data["total_count"]:
                    break
            selected = choose(pages, enabled=enabled, attempt=attempt)
    except (OSError, ValueError, KeyError, TypeError):
        print("::notice::Fleet inventory unavailable/incomplete; retaining GitHub-hosted capacity")
    with open(os.environ["GITHUB_OUTPUT"], "a") as out:
        out.write("fleet=" + ("true" if selected else "false") + "\n")
    print("Dedicated fleet selected" if selected else "GitHub selected")


class ObservationError(ValueError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ObservationError("authenticated API redirected")


class APIPage:
    def __init__(self, body, next_page):
        self.body, self.next_page = body, next_page


def shared_capacity(repository, token, namespace_cap=20):
    """Read the existing shared discovery endpoint, accepting only fresh coverage."""
    if not token:
        return None
    request = urllib.request.Request(
        "https://github-state.taucetiproject.org/v1/runner-capacity?" + urllib.parse.urlencode(dict(repository=repository, namespace_cap=namespace_cap)),
        headers={"Authorization": "Bearer " + token, "User-Agent": "TauCetiFleetPicker/2.0"})
    # The shared service retains discovery after a caller stops waiting.
    # Keep the existing HTTP wait; later callers can reuse a completed scan.
    with urllib.request.build_opener(NoRedirect()).open(request, timeout=25) as response:
        raw = response.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise ObservationError("capacity observation exceeds bound")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ObservationError("invalid shared capacity response")
    now = time.time() * 1000
    def numeric(n):
        return type(n) in (int, float) and math.isfinite(n)
    if (value.get("complete") is not True or value.get("organization") != repository.split("/")[0]
            or type(value.get("busy")) is not int or not 0 <= value["busy"] <= 10000
            or not numeric(value.get("observed_at")) or not -5000 <= now - value["observed_at"] <= 150000
            or not numeric(value.get("retry_at")) or value["retry_at"] <= now):
        raise ObservationError("incomplete or stale shared capacity")
    reason = value.get("placement_unavailable")
    if reason is not None and (not isinstance(reason, str) or not re.fullmatch(r"capacity_[a-z_]{1,64}", reason)):
        reason = None
    result = dict(github_busy=value["busy"], namespace_busy=None, queued_fleet=None, placement_unavailable=reason)
    result["snapshot_age_seconds"] = max(0, int((now - value["observed_at"]) / 1000))
    # Running counts can be complete while queued placement discovery is only
    # partial. Such a snapshot cannot authorize intentionally waiting PR work.
    result["fleet_queue_complete"] = (value.get("routing_version") == 2
                                      and type(value.get("fleet_queue_version")) is int
                                      and value["fleet_queue_version"] == 1
                                      and value.get("placement_unavailable") is None)
    lower = value.get("namespace_busy_lower_bound")
    if type(lower) is int and 0 <= lower <= 10000:
        result["namespace_busy_lower_bound"] = lower
    queued = value.get("queued_fleet")
    if queued is not None:
        if (not isinstance(queued, list) or len(queued) > 10000
                or any(not isinstance(labels, list) or len(labels) > 100 or any(not isinstance(v, str) for v in labels) for labels in queued)):
            raise ObservationError("invalid shared fleet reservations")
        result["queued_fleet"] = [set(labels) for labels in queued]
    if value.get("routing_version") == 2:
        if type(value.get("namespace_busy")) is not int or not 0 <= value["namespace_busy"] <= 10000 or queued is None:
            raise ObservationError("invalid shared placement capacity")
        result["namespace_busy"] = value["namespace_busy"]
    return result


class GitHubRead:
    def __init__(self, token, reserve):
        self.token, self.reserve, self.remaining = token, reserve, None
        self.lock = threading.Lock()
        self.calls = 0

    def read(self, path):
        with self.lock:
            if self.remaining is not None:
                if self.remaining <= self.reserve:
                    raise ObservationError("API quota reserve protected")
                self.remaining -= 1
            self.calls += 1
        request = urllib.request.Request("https://api.github.com/" + path, headers={
            "Authorization": "Bearer " + self.token, "Accept": "application/vnd.github+json",
            "User-Agent": "TauCetiFleetPicker/2.0"})
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=20) as response:
            raw = response.read(4 * 1024 * 1024 + 1)
            remaining = response.headers.get("X-RateLimit-Remaining", "")
            if remaining.isdigit():
                with self.lock:
                    self.remaining = min(self.remaining, int(remaining)) if self.remaining is not None else int(remaining)
        if len(raw) > 4 * 1024 * 1024:
            raise ObservationError("API observation exceeds size bound")
        return APIPage(json.loads(raw), 'rel="next"' in response.headers.get("Link", ""))

    def preflight(self):
        self.remaining = self.read("rate_limit").body["resources"]["core"]["remaining"]
        if type(self.remaining) is not int or self.remaining <= self.reserve:
            raise ObservationError("API quota reserve protected")


def pages(read, path, key):
    found, total = [], None
    for page in range(1, 21):
        data = read(path + ("&" if "?" in path else "?") + f"per_page=100&page={page}")
        linked = isinstance(data, APIPage)
        more = data.next_page if linked else None
        data = data.body if linked else data
        batch = data if key is None else data[key]
        if not isinstance(batch, list):
            raise ObservationError("invalid API inventory")
        if key is not None and (not linked or key == "runners"):
            count = data["total_count"]
            if type(count) is not int or count < 0 or total is not None and count != total:
                raise ObservationError("API inventory changed between pages")
            total = count
        found.extend(batch)
        if linked and key == "runners" and not more and len(found) != total:
            raise ObservationError("incomplete runner inventory")
        if linked and not more or not linked and (key is None and len(batch) < 100 or key is not None and len(found) == total):
            return found
        if not batch or total is not None and len(found) > total:
            break
    raise ObservationError("incomplete API inventory")


def namespace_labels(labels):
    return any(label.startswith(("nscloud-", "namespace-profile-")) for label in labels)


CONTROL_JOBS = {"pick", "pick-runner", "recover", "retry-status", "publish", "finalize-merge-group-build", "finalize-batch"}


def build_job(job):
    name = str(job.get("name", "")).split(" / ")[-1]
    return name not in CONTROL_JOBS and not any("-2x4-" in label for label in job.get("labels", []))


def scan_capacity(read, *, repository):
    """The existing org-wide scan, also counting Namespace builds and queued fleet targets."""
    owner = repository.split("/")[0]
    repos = pages(read, f"orgs/{owner}/repos", None)
    names = [r["name"] for r in repos if not r.get("archived")]
    if any(not re.fullmatch(r"[A-Za-z0-9_.-]+", name) for name in names):
        raise ObservationError("invalid repository identity")
    def runs(name):
        result = pages(read, f"repos/{owner}/{name}/actions/runs?status=in_progress", "workflow_runs")
        result += pages(read, f"repos/{owner}/{name}/actions/runs?status=queued", "workflow_runs")
        return [(f"{owner}/{name}", run["id"]) for run in result]
    with ThreadPoolExecutor(max_workers=8) as pool:
        active = sorted({entry for batch in pool.map(runs, names) for entry in batch})
        batches = list(pool.map(lambda entry: pages(read, f"repos/{entry[0]}/actions/runs/{entry[1]}/jobs", "jobs"), active))
    github, namespace, queued = 0, 0, []
    for batch in batches:
        for job in batch:
            labels = job.get("labels", [])
            if not isinstance(labels, list) or any(not isinstance(label, str) for label in labels):
                raise ObservationError("invalid runner labels")
            status = job.get("status")
            if status == "in_progress" and not namespace_labels(labels) and "self-hosted" not in labels:
                github += 1
            if status in ("queued", "in_progress") and namespace_labels(labels) and build_job(job):
                namespace += 1
            if status in ("queued", "pending", "waiting", "requested") and "self-hosted" in labels:
                queued.append(set(labels))
    return dict(github_busy=github, namespace_busy=namespace, queued_fleet=queued, fleet_queue_complete=True)


def resolve_machines(config, runners):
    """Resolve an enrollment label to exactly one permanent machine identity."""
    result = {}
    for name, source in config.items():
        machine = dict(source, name=name)
        identity = machine.get("machine_id")
        if not identity:
            label = "fleet-host-" + machine["enrollment_name"].lower()
            identities = set()
            for runner in runners:
                labels = {str(label.get("name", "")).lower() for label in runner.get("labels", [])}
                if label in labels:
                    identities.update(v.removeprefix("fleet-") for v in labels if re.fullmatch(r"fleet-[a-f0-9]{32}", v))
            if len(identities) != 1:
                continue
            identity = identities.pop()
        machine["machine_id"] = identity
        result[name] = machine
    return result


def discover_machines(runners):
    """Discover live membership within the caller's trusted runner-group inventory.

    Labels identify a host; they do not grant membership in the trusted group.
    The class, online/busy state, exact instance and queued reservation checks
    remain in ranked_runners. Ambiguous host labels cannot advertise capacity.
    """
    identities = set()
    for runner in runners:
        labels = {str(label.get("name", "")).lower() for label in runner.get("labels", [])}
        own = [label.removeprefix("fleet-") for label in labels if re.fullmatch(r"fleet-[a-f0-9]{32}", label)]
        if len(own) == 1:
            identities.add(own[0])
    return [dict(name="fleet", machine_id=identity) for identity in sorted(identities)]


def route(*, kind, order, machines, runner_pages, observed, github_budget, namespace_cap, excluded=(), selection_key="", pr_queue_limit=0, namespace_enabled=False, pr_overflow_pool="github"):
    """Choose in the configured preference order using one bounded observation.

    Limits are approximate: simultaneous pickers can observe the same spare slot.
    Only a complete Namespace count below its cap establishes spare capacity.
    Partial counts retain evidence of saturation; unknown capacity is skipped.
    """
    if type(github_budget) is not int or github_budget < 1 or type(namespace_cap) is not int or namespace_cap < 0:
        raise ObservationError("invalid capacity budgets")
    if kind != "pr":
        pr_queue_limit = 0
        pr_overflow_pool = "github"
    if type(pr_queue_limit) is not int or not 0 <= pr_queue_limit <= 10:
        raise ObservationError("invalid fleet PR queue limit")
    if pr_overflow_pool not in ("github", "fleet"):
        raise ObservationError("invalid fleet PR overflow pool")
    queued_pr = None
    online_pr = []
    try:
        resolved = resolve_machines(machines, inventory(runner_pages)) if runner_pages else {}
        reserved = set()
        for runner in inventory(runner_pages) if runner_pages else []:
            labels = {str(label.get("name", "")).lower() for label in runner.get("labels", [])}
            if any(queued <= labels for queued in (observed.get("queued_fleet") or [])):
                reserved.add(runner["id"])
        ranked = ranked_runners(runner_pages, kind=kind, machines=[resolved[n] for n in order if n in resolved and n != "fleet"], reserved=reserved) if kind in ("pr", "staging") and runner_pages else []
        discovered = ranked_runners(runner_pages, kind=kind, machines=discover_machines(inventory(runner_pages)), reserved=reserved) if "fleet" in order and kind in ("pr", "staging") and runner_pages else []
        # A small shared PR backlog feeds the next available host. Only complete
        # queue coverage and currently online PR registrations justify waiting;
        # staging/control-only runners cannot keep this queue open.
        backlog = []
        if kind == "pr" and "fleet" in order and runner_pages:
            online_pr = ranked_runners(runner_pages, kind="pr", machines=discover_machines(inventory(runner_pages)), allow_busy=True)
            online_pr = [r for r in online_pr if r["machine_id"] not in excluded]
            if (pr_queue_limit
                    and observed.get("fleet_queue_complete") is True
                    and isinstance(observed.get("queued_fleet"), list) and not observed.get("placement_unavailable")):
                actual_labels = {runner["id"]: {label["name"].lower() for label in runner["labels"]}
                                 for runner in inventory(runner_pages)}
                labels = [actual_labels[r["runner_id"]] for r in online_pr]
                queued_pr = sum(fleet_pr_job(queued) or (
                                   not queued & {"tauceti-fleet-staging", "tauceti-fleet-queue-control"}
                                   and any(queued <= target for target in labels))
                                for queued in observed["queued_fleet"])
                if queued_pr < pr_queue_limit:
                    backlog = online_pr
    except (ValueError, KeyError, TypeError):
        print("::warning::Fleet configuration or inventory invalid; retaining cloud choices")
        resolved, ranked, discovered, backlog, online_pr = {}, [], [], [], []
    for name in order:
        if name == "namespace":
            if namespace_enabled and name not in excluded and observed.get("namespace_busy") is not None and observed["namespace_busy"] < namespace_cap:
                return dict(pool="namespace")
            continue
        if name in excluded or name in resolved and resolved[name]["machine_id"] in excluded:
            continue
        if name == "github" and observed.get("github_busy") is not None and observed["github_busy"] <= github_budget:
            return dict(pool="github")
        candidates = discovered if name == "fleet" else [r for r in ranked if r["machine"] == name]
        candidates = [r for r in candidates if r["machine_id"] not in excluded]
        if candidates:
            # Spread concurrent jobs within the preferred tier. Hashing across
            # every eligible guest could strand a reserved staging slot while
            # consuming the host's general-purpose PR capacity.
            staging_only = [r for r in candidates if r["staging_only"]]
            if staging_only:
                candidates = staging_only
            offset = int(hashlib.sha256(selection_key.encode()).hexdigest(), 16) if selection_key else 0
            return dict(candidates[offset % len(candidates)], pool=name)
        if name == "fleet" and backlog:
            return dict(pool="fleet", labels=["self-hosted", "linux", "x64", "tauceti-fleet-pr"],
                        queued_pr=queued_pr, pr_queue_limit=pr_queue_limit)
    if kind == "pr" and pr_overflow_pool == "fleet" and "fleet" not in excluded and online_pr:
        return dict(pool="fleet", labels=["self-hosted", "linux", "x64", "tauceti-fleet-pr"], waiting=True)
    return dict(pool="github", waiting=True)


MAIN_INTEGRATION_LABELS = ["self-hosted", "linux", "x64", "tauceti-fleet-pr"]

# Priority PR builds (the caller's vars.FLEET_PRIORITY_LABEL names the PR label; empty is off)
# target this class. The broker gives it to every Fleet PR runner, so priority builds can use
# any of them, and hosts register runners with only this class while priority builds wait, so
# those runners take no other PR build (TauCetiFleet services/ci-broker README, "Priority PR builds").
PRIORITY_CLASS = "tauceti-fleet-pr-priority"
PRIORITY_LABELS = ["self-hosted", "linux", "x64", PRIORITY_CLASS]


def priority_label(environment):
    """The configured priority PR label, compared case-insensitively; empty means off."""
    return (environment.get("PRIORITY_LABEL") or "").strip().lower()


def pr_labels(environment, repository, source):
    """The build's PR labels: the event's own list when it has one, else one bounded read.

    A Forgejo PR's labels come from its forge, which serves them publicly; a GitHub PR number
    is read with the job's token. Anything unreadable raises, which means "not a priority build".
    """
    raw = environment.get("PR_LABELS") or ""
    if raw:
        value = json.loads(raw)
        if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
            raise ObservationError("invalid event labels")
        return {v.strip().lower() for v in value}
    number = environment.get("PR_NUMBER") or ""
    if not re.fullmatch(r"[1-9][0-9]{0,9}", number):
        raise ObservationError("no PR number")
    headers = {"Accept": "application/json", "User-Agent": "TauCetiFleetPicker/2.0"}
    if source == "forgejo":
        base = (environment.get("FORGEJO_URL") or "https://git.taucetiproject.org").rstrip("/")
        name = environment.get("FORGEJO_REPOSITORY") or repository
        if urllib.parse.urlsplit(base).scheme != "https" or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", name):
            raise ObservationError("invalid Forgejo repository")
        url = f"{base}/api/v1/repos/{name}/issues/{number}/labels"
    elif source == "github":
        url = f"https://api.github.com/repos/{repository}/pulls/{number}"
        headers.update(Authorization="Bearer " + environment.get("GH_TOKEN", ""), Accept="application/vnd.github+json")
    else:
        raise ObservationError("unknown PR source")
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.build_opener(NoRedirect()).open(request, timeout=10) as response:
        raw = response.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ObservationError("PR labels exceed bound")
    value = json.loads(raw)
    labels = value if source == "forgejo" else value.get("labels")
    if not isinstance(labels, list) or any(not isinstance(v, dict) or not isinstance(v.get("name"), str) for v in labels):
        raise ObservationError("invalid PR labels")
    return {v["name"].strip().lower() for v in labels}


def priority_build(environment, repository, source):
    label = priority_label(environment)
    if not label:
        return False
    try:
        if label in pr_labels(environment, repository, source):
            return True
        # An event's labels are a snapshot from when it happened: an `opened` event usually
        # predates the PR's labelling. Without the label there, read the PR's current labels.
        return bool(environment.get("PR_LABELS")) and label in pr_labels(dict(environment, PR_LABELS=""), repository, source)
    except Exception:  # any read failure, including http.client protocol errors, means ordinary routing
        print(f"::warning::Labels of PR {environment.get('PR_NUMBER') or '?'} unavailable; routing it as an ordinary PR build")
        return False


def priority_capacity(runner_pages):
    """Whether an online Fleet runner offers the priority class; otherwise route normally."""
    try:
        return any(runner.get("status") == "online"
                   and PRIORITY_CLASS in {str(label.get("name", "")).lower() for label in runner.get("labels", [])}
                   for runner in inventory(runner_pages)) if runner_pages else False
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def fleet_pr_job(labels):
    """A queued job waiting for a Fleet PR runner, ordinary or priority."""
    return "tauceti-fleet-pr" in labels or PRIORITY_CLASS in labels


def main_integration_route(runner_pages, observed, min_idle):
    """Idle Fleet PR capacity for the queue's main-integration build, or none.

    The build is optional work on spare capacity: it never uses GitHub-hosted or Namespace
    runners, and only runs when at least `min_idle` online PR runners are idle and no Fleet PR
    job is known to be waiting. Anything unknown or unreadable means busy.
    """
    if type(min_idle) is not int or min_idle < 1:
        raise ObservationError("invalid main-integration idle threshold")
    try:
        runners = inventory(runner_pages) if runner_pages else []
        idle = len(ranked_runners(runner_pages, kind="pr", machines=discover_machines(runners))) if runners else 0
        queued = observed.get("queued_fleet")
        waiting = None
        # Only a complete queue observation can show that no PR job is waiting.
        if (isinstance(queued, list) and observed.get("fleet_queue_complete") is True
                and not observed.get("placement_unavailable")):
            waiting = sum(fleet_pr_job(labels) for labels in queued)
    except (ValueError, KeyError, TypeError):
        return dict(pool="busy", idle=0)
    if idle >= min_idle and waiting == 0:
        return dict(pool="fleet", labels=list(MAIN_INTEGRATION_LABELS), idle=idle)
    return dict(pool="busy", idle=idle)


def main_integration_main(environment, repository):
    raw = (environment.get("MAIN_INTEGRATION_MIN_IDLE") or "").strip()
    min_idle = int(raw) if raw.isdigit() and int(raw) > 0 else 8
    if environment.get("MAIN_INTEGRATION_PRIORITY") == "pr":
        # The queue's PR build of a head no GitHub event builds (a Forgejo PR): it waits for the
        # Fleet PR class with every other PR build instead of looking for idle capacity. Any other
        # value, including none, keeps the idle-only route. A PR carrying the priority label
        # waits on the priority class instead, while an online runner offers it.
        priority = (priority_build(environment, repository, environment.get("PR_SOURCE") or "github")
                    and priority_capacity(fleet_inventory(environment, repository)))
        labels = PRIORITY_LABELS if priority else MAIN_INTEGRATION_LABELS
        target = json.dumps(dict(group="TauCetiFleet", labels=list(labels)), separators=(",", ":"))
        values = dict(runner=target, pool="fleet", idle="", attempt=environment["GITHUB_RUN_ATTEMPT"])
        with open(environment["GITHUB_OUTPUT"], "a") as out:
            out.write("".join(f"{k}={v}\n" for k, v in values.items()))
        print("CI class=main-integration; priority=pr; " + (
            f"PR labelled {priority_label(environment)}: queued on the Fleet PR priority class, ahead of other PR builds"
            if priority else "queued on the Fleet PR class"))
        return
    observed = dict(queued_fleet=None)
    try:
        observed = shared_capacity(repository, environment.get("GITHUB_STATE_TOKEN", ""), 1) or observed
    except (OSError, ValueError, KeyError, TypeError):
        print("::warning::Shared capacity unavailable; treating the Fleet PR pool as busy")
    try:
        runner_pages = fleet_inventory(environment, repository)
    except (OSError, ValueError, KeyError, TypeError):
        runner_pages = []
    selected = main_integration_route(runner_pages, observed, min_idle)
    target = json.dumps(dict(group="TauCetiFleet", labels=selected["labels"]), separators=(",", ":")) if selected["pool"] == "fleet" else ""
    values = dict(runner=target, pool=selected["pool"], idle=selected["idle"], attempt=environment["GITHUB_RUN_ATTEMPT"])
    with open(environment["GITHUB_OUTPUT"], "a") as out:
        out.write("".join(f"{k}={v}\n" for k, v in values.items()))
    print(f"CI class=main-integration; pool={selected['pool']}; idle Fleet PR runners={selected['idle']} (need {min_idle}); "
          f"waiting Fleet jobs={'unknown' if not isinstance(observed.get('queued_fleet'), list) else len(observed['queued_fleet'])}")


def failed_placements(read, repository, run_id, attempt):
    """A same-run retry skips only pools whose earlier job never acquired a runner."""
    excluded = set()
    for prior in range(max(1, attempt - 3), attempt):
        jobs = pages(read, f"repos/{repository}/actions/runs/{run_id}/attempts/{prior}/jobs", "jobs")
        # A caller's stub prefixes reusable-workflow jobs with `<caller job> / `.
        builds = [j for j in jobs if str(j.get("name", "")).split(" / ")[-1] == "sandboxed-build"]
        if len(builds) > 1:
            raise ObservationError("ambiguous prior build placement")
        for job in builds:
            if job.get("status") != "completed" or job.get("conclusion") != "cancelled" or job.get("runner_id") or job.get("runner_name"):
                continue
            labels = job.get("labels", [])
            excluded.update(label.removeprefix("fleet-") for label in labels if re.fullmatch(r"fleet-[a-f0-9]{32}", label))
            if namespace_labels(labels):
                excluded.add("namespace")
    return excluded


def fleet_inventory(environment, repository):
    """Read current dedicated-runner availability, without cloud discovery."""
    runner_pages = []
    try:
        if environment.get("FLEET_CI_ENABLED") == "true" and environment.get("FLEET_READ_TOKEN"):
            reader = GitHubRead(environment["FLEET_READ_TOKEN"], 0)
            group = int(environment["FLEET_RUNNER_GROUP_ID"])
            if group <= 0:
                raise ObservationError("invalid fleet runner group")
            runners = pages(reader.read, f"orgs/{repository.split('/')[0]}/actions/runner-groups/{group}/runners", "runners")
            runner_pages = [dict(total_count=len(runners), runners=runners)]
    except (OSError, ValueError, KeyError, TypeError):
        print("::notice::Fleet inventory unavailable; retaining cloud choices")
    return runner_pages


def namespace_policy(config, environment):
    """Runtime controls override project defaults; invalid controls disable Namespace."""
    enabled = config.get("namespace_enabled", False)
    override = environment.get("NAMESPACE_ENABLED", "").strip().lower()
    if override:
        enabled = {"true": True, "false": False}.get(override)
    cap = environment.get("NAMESPACE_BUILD_CAP") or config.get("namespace_build_cap", 20)
    if (type(enabled) is not bool or isinstance(cap, bool)
            or not re.fullmatch(r"[0-9]{1,3}", str(cap).strip()) or not 0 <= int(cap) <= 64):
        print("::warning::Invalid Namespace controls; Namespace disabled (enabled=true/false, cap=0..64)")
        return False, 0
    cap = int(cap)
    return enabled and cap > 0, cap


def route_main():
    environment = os.environ
    repository = environment["GITHUB_REPOSITORY"]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ObservationError("invalid repository")
    config = tomllib.loads(Path("tauceti.toml").read_text())["services"]["fleet"]
    kind = environment.get("FLEET_JOB_KIND", "other")
    if kind == "main-integration":
        return main_integration_main(environment, repository)
    budget = int(environment.get("BUDGET") or "18")
    namespace_enabled, namespace_cap = namespace_policy(config, environment)
    pr_queue_limit = config.get("pr_queue_limit", 0)
    pr_overflow_pool = config.get("pr_overflow_pool", "github")
    observed = dict(github_busy=None, namespace_busy=None, queued_fleet=None)
    token = environment.get("GH_TOKEN", "")
    fallback = environment.get("FALLBACK_TOKEN", "")
    capacity_reader = None
    readers = [(token, int(environment.get("API_RESERVE") or "1500"))]
    if fallback and fallback != token:
        readers.append((fallback, int(environment.get("REPOSITORY_API_RESERVE") or "250")))
    try:
        observed = shared_capacity(repository, environment.get("GITHUB_STATE_TOKEN", ""), max(1, namespace_cap)) or observed
    except (OSError, ValueError, KeyError, TypeError):
        print("::warning::Shared capacity unavailable; retaining native runner fallback")
    order = config.get("staging_order" if kind == "staging" else "pr_order", ["github", "fleet"])
    if not namespace_enabled:
        order = [name for name in order if name != "namespace"]
    excluded = set()
    attempt = int(environment["GITHUB_RUN_ATTEMPT"])
    if attempt > 1 and kind != "pr":
        try:
            if capacity_reader is None:
                for credential, reserve in readers:
                    try:
                        capacity_reader = GitHubRead(credential, reserve)
                        capacity_reader.preflight()
                        break
                    except (OSError, ValueError, KeyError, TypeError):
                        capacity_reader = None
                if capacity_reader is None:
                    raise ObservationError("retry placement history unavailable")
            excluded = failed_placements(capacity_reader.read, repository, environment["GITHUB_RUN_ID"], attempt)
        except (OSError, ValueError, KeyError, TypeError):
            print("::notice::Retry placement history unavailable; using current runner availability")
    # A PR carrying the configured priority label waits on the priority class, which only
    # priority builds and the runners hosts register for them while those builds wait share,
    # so it starts before every ordinary PR build already queued. Without an online runner
    # offering that class (an older broker), it is routed like any other PR build.
    selected = None
    if kind == "pr" and priority_build(environment, repository, "github"):
        runner_pages = fleet_inventory(environment, repository)
        if priority_capacity(runner_pages):
            selected = dict(pool="fleet", labels=list(PRIORITY_LABELS), priority=True)
    if selected is None:
        # Walk the same preference order for every job class using shared observations
        # first. Discover missing cloud capacity only when reaching that pool, so
        # unknown capacity further down cannot veto a ready earlier machine.
        cloud_counts = dict(github=observed["github_busy"], namespace=observed["namespace_busy"])
        cloud_limits = dict(github=budget + 1, namespace=namespace_cap)
        ready_order = []
        needs_cloud_capacity = False
        for name in order:
            if name in excluded:
                continue
            if name in cloud_counts and cloud_counts[name] is None:
                needs_cloud_capacity = True
                break
            ready_order.append(name)
            if name in cloud_counts and cloud_counts[name] < cloud_limits[name]:
                break
        inventory_read = any(name not in cloud_counts for name in ready_order)
        runner_pages = fleet_inventory(environment, repository) if inventory_read else []
        candidate = route(kind=kind, order=ready_order, machines=config.get("machines", {}), runner_pages=runner_pages,
                          observed=observed, github_budget=budget, namespace_cap=namespace_cap, excluded=excluded,
                          selection_key=environment["GITHUB_RUN_ID"], pr_queue_limit=pr_queue_limit,
                          namespace_enabled=namespace_enabled, pr_overflow_pool=pr_overflow_pool)
        selected = None if candidate.get("waiting") else candidate
        scanned = False
        # A configured shared service owns the bounded organization scan. A partial
        # result or outage must not fan out into another scan from every queued picker.
        if selected is None and needs_cloud_capacity and not environment.get("GITHUB_STATE_TOKEN"):
            for credential, reserve in readers:
                try:
                    reader = GitHubRead(credential, reserve)
                    reader.preflight()
                    observed = scan_capacity(reader.read, repository=repository)
                    capacity_reader = reader
                    scanned = True
                    break
                except (OSError, ValueError, KeyError, TypeError):
                    print("::notice::Capacity scan incomplete or API reserve protected")
        # Refresh availability after a slow direct scan, or read it for the first
        # time after reaching machines beyond a previously unknown cloud pool.
        if selected is None and (not inventory_read or scanned):
            runner_pages = fleet_inventory(environment, repository)
        selected = selected or route(kind=kind, order=order, machines=config.get("machines", {}), runner_pages=runner_pages,
                         observed=observed, github_budget=budget, namespace_cap=namespace_cap, excluded=excluded or (),
                         selection_key=environment["GITHUB_RUN_ID"], pr_queue_limit=pr_queue_limit,
                         namespace_enabled=namespace_enabled, pr_overflow_pool=pr_overflow_pool)
    target = "ubuntu-24.04"
    if selected["pool"] == "namespace":
        staging = kind == "staging"
        target = [f"nscloud-ubuntu-24.04-amd64-{'16x32' if staging else '8x16'}-with-features" + (";job.priority=1" if staging else ""),
                  "namespace-features:container.privileged=true" + (f";github.run-id={environment['GITHUB_RUN_ID']}" if staging else "")]
    elif selected["pool"] != "github":
        labels = selected["labels"]
        if kind == "pr":
            # Availability chooses a pool, not a disposable runner. GitHub can
            # assign a replacement guest if another job wins the observed slot.
            labels = [label for label in labels if not label.startswith("fleet-instance-")
                      and (selected["pool"] != "fleet" or not label.startswith("fleet-"))]
        target = dict(group="TauCetiFleet", labels=labels)
    values = dict(runner=json.dumps(target, separators=(",", ":")), pool=selected["pool"],
                  queued_pr=selected.get("queued_pr"), pr_queue_limit=pr_queue_limit,
                  fleet=str(selected["pool"] not in ("github", "namespace")).lower(),
                  github=str(selected["pool"] == "github").lower(), busy=observed["github_busy"],
                  namespace_busy=observed["namespace_busy"], namespace_busy_lower_bound=observed.get("namespace_busy_lower_bound"),
                  placement_unavailable=observed.get("placement_unavailable"), budget=budget, namespace_cap=namespace_cap,
                  namespace_slot=int(environment["GITHUB_RUN_ID"]) % max(1, namespace_cap),
                  namespace_enabled=str(namespace_enabled).lower(),
                  attempt=environment["GITHUB_RUN_ATTEMPT"])
    with open(environment["GITHUB_OUTPUT"], "a") as out:
        out.write("".join(f"{k}={v if v is not None else ''}\n" for k, v in values.items()))
    lower = observed.get("namespace_busy_lower_bound")
    if observed["namespace_busy"] is not None:
        namespace_count = str(observed["namespace_busy"])
        namespace_inventory = "complete"
        namespace_state = "cap reached" if observed["namespace_busy"] >= namespace_cap else "capacity available"
    else:
        namespace_count = f">={lower}" if lower is not None else "unknown"
        namespace_inventory = "partial" if lower is not None else "unavailable"
        namespace_state = "cap reached" if lower is not None and lower >= namespace_cap else "capacity unknown"
    message = (f"CI class={kind}; pool={selected['pool']}; GitHub busy={observed['github_busy']}/{budget}; "
               f"Namespace builds queued/running={namespace_count}/{namespace_cap}; "
               f"inventory={namespace_inventory}; {namespace_state}")
    if observed.get("placement_unavailable"):
        message += f"; reason={observed['placement_unavailable']}"
    if selected.get("priority"):
        message += f"; PR labelled {priority_label(environment)}: queued on the Fleet PR priority class, ahead of other PR builds"
    elif selected.get("queued_pr") is not None:
        message += f"; waiting for shared fleet PR capacity ({selected['queued_pr']}/{pr_queue_limit} observed waiting)"
        if observed.get("snapshot_age_seconds") is not None:
            message += f"; queue observation age={observed['snapshot_age_seconds']}s"
    elif selected.get("waiting") and selected["pool"] == "fleet":
        message += "; all pools saturated; waiting for shared fleet PR capacity"
    message += f"; Namespace enabled={str(namespace_enabled).lower()} (approximate cap)."
    print(message)
    if environment.get("GITHUB_STEP_SUMMARY"):
        with open(environment["GITHUB_STEP_SUMMARY"], "a") as out:
            out.write(message + "\n")


# Every GitHub-hosted bulk build waits in one of these repository concurrency groups, one build
# running per group, so the groups are the hosted build budget (pr-build.yml). The prefix is stable:
# resizing the budget reuses the same groups.
HOSTED_GROUP_PREFIX = "tauceti-hosted-bulk-"
# How many groups a pick compares. The least loaded of a few random choices balances the groups
# almost as well as reading every group, at a fraction of the reads of the caller's repository token.
HOSTED_SLOT_CHOICES = 3


def hosted_budget(raw):
    """The hosted group count: `HOSTED_RUNNER_BUDGET` clamped to 1..19, 12 when unset or invalid."""
    raw = (raw or "").strip()
    return max(1, min(19, int(raw) if raw.isdigit() else 12))


def hosted_slot_candidates(run_id, slots, choices=HOSTED_SLOT_CHOICES):
    """The groups one run compares: its fixed `run_id % slots` group first, then distinct others
    chosen pseudo-randomly from the run id, so concurrent pickers spread out."""
    first = run_id % slots
    others = [slot for slot in range(slots) if slot != first]
    seed = int.from_bytes(hashlib.sha256(str(run_id).encode()).digest()[:8], "big")
    chosen = []
    for _ in range(min(choices, slots) - 1):
        chosen.append(others.pop(seed % len(others)))
        seed //= 97
    return [first, *chosen]


def hosted_group_load(read, repository, slot):
    """Builds running or waiting in one hosted group. GitHub answers 404 for an inactive group."""
    try:
        value = read(f"repos/{repository}/actions/concurrency_groups/{HOSTED_GROUP_PREFIX}{slot}").body
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return 0
        raise
    count = value.get("total_count") if isinstance(value, dict) else None
    if type(count) is not int or not 0 <= count <= 10000:
        raise ObservationError("invalid concurrency group")
    return count


def choose_hosted_slot(read, repository, run_id, slots):
    """The least loaded of the run's candidate groups; ties keep the earlier candidate. Returns the
    slot and the observed loads; an unreadable group stops the comparison (the caller falls back)."""
    loads = {}
    for slot in hosted_slot_candidates(run_id, slots):
        loads[slot] = hosted_group_load(read, repository, slot)
        if loads[slot] == 0:
            break
    return min(loads, key=lambda slot: (loads[slot], list(loads).index(slot))), loads


def hosted_slot_main():
    """Write `slot=` for a build the picker sent to GitHub-hosted capacity.

    The group is fixed once the build job is queued, so a build that holds its group for hours
    strands every build behind it. Choosing the least loaded of a few groups at pick time sends new
    builds away from such a group. Any failure falls back to the fixed `run_id % slots` group."""
    environment = os.environ
    repository = environment["GITHUB_REPOSITORY"]
    run_id = int(environment["GITHUB_RUN_ID"])
    slots = hosted_budget(environment.get("BUDGET"))
    slot, note = run_id % slots, "fixed group"
    try:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
            raise ObservationError("invalid repository")
        reader = GitHubRead(environment.get("GH_TOKEN", ""), int(environment.get("API_RESERVE") or "250"))
        reader.preflight()
        slot, loads = choose_hosted_slot(reader.read, repository, run_id, slots)
        note = "least loaded of " + ", ".join(f"group {k}: {v}" for k, v in loads.items())
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"::notice::Hosted group loads unavailable ({type(error).__name__}); using the fixed group")
    with open(environment["GITHUB_OUTPUT"], "a") as out:
        out.write(f"slot={slot}\n")
    message = f"Hosted bulk group {slot} of {slots} ({note})."
    print(message)
    if environment.get("GITHUB_STEP_SUMMARY"):
        with open(environment["GITHUB_STEP_SUMMARY"], "a") as out:
            out.write(message + "\n")


def main():
    if sys.argv[1:] == ["--route"]:
        route_main()
    elif sys.argv[1:] == ["--hosted-slot"]:
        hosted_slot_main()
    else:
        legacy_main()


if __name__ == "__main__":
    main()
