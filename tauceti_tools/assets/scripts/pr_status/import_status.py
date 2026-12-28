"""Shared ownership check over the existing PR-status transport."""

from tauceti_tools.queue_guard import _QUERY, label_state


def _consistent(pr, head, expected):
    """A later live read must not revive an outdated readiness decision."""
    base, labels, statuses = expected
    if (not pr or pr["headRefOid"] != head or pr["baseRefOid"] != base
            or pr["state"] != "OPEN" or pr["isDraft"] or pr["baseRefName"] != "main"
            or pr["mergeable"] != "MERGEABLE" or pr["labels"]["pageInfo"]["hasNextPage"]
            or {r["name"].lower() for r in pr["labels"]["nodes"]} != labels):
        return False
    commits = pr["commits"]["nodes"]
    if len(commits) != 1 or commits[0]["commit"]["oid"] != head:
        return False
    contexts = (commits[0]["commit"]["status"] or {}).get("contexts", [])
    live = {c["context"]: c["state"].lower() for c in contexts}
    return all(live.get(k) == statuses.get(k) for k in ("build", "scope", "bump-guard"))


def owns_label(number, head, repo, *, clearing=False, retry=False, expected=None):
    from readiness import graphql

    owner, name = repo.split("/")
    pr = graphql(_QUERY, owner=owner, name=name, number=number)
    if expected is not None:
        # A newer live observation can invalidate a cached green decision
        # independently of who owns the label. None means defer both actions.
        if not _consistent(pr, head, expected):
            return None
        from tauceti_tools.survey_facts import latest_import_request

        for event in reversed(pr["timelineItems"]["nodes"]):
            if not event:
                return None
            if event["__typename"] == "IssueComment":
                author = event.get("author") or {}
                if author.get("__typename") == "Bot" and author.get("login") == "tauceti-review-bot":
                    body = dict(user=dict(login="tauceti-review-bot[bot]"), body=event["body"])
                    if latest_import_request([body]):
                        if latest_import_request([body], base=pr["baseRefOid"]) == head:
                            return None
                        break
            elif (event["__typename"] == "UnlabeledEvent"
                  and (event.get("label") or {}).get("name", "").lower() == "needs-rebase"):
                break
    return label_state(pr, number, head, clearing=clearing, retry=retry)


def withdrawn(number, head, repo, *, expected=None):
    """Only explicit withdrawal cancels a matching veto. An incomplete history cannot."""
    from readiness import graphql

    from tauceti_tools.survey_facts import latest_import_request

    owner, name = repo.split("/")
    pr = graphql(_QUERY, owner=owner, name=name, number=number)
    if not pr or pr["headRefOid"] != head or (expected is not None and not _consistent(pr, head, expected)):
        return False
    for event in reversed(pr["timelineItems"]["nodes"]):
        if not event:
            return False
        if event["__typename"] == "IssueComment":
            author = event.get("author") or {}
            if author.get("__typename") == "Bot" and author.get("login") == "tauceti-review-bot":
                row = dict(user=dict(login="tauceti-review-bot[bot]"), body=event["body"])
                if latest_import_request([row]) == head:
                    return False
        elif (event.get("label") or {}).get("name", "").lower() == "needs-rebase":
            if event["__typename"] == "UnlabeledEvent":
                return True
            actor = event.get("actor") or {}
            if actor.get("login") and (actor["login"] != "tauceti-review-bot" or actor.get("__typename") != "Bot"):
                return True
    return False
