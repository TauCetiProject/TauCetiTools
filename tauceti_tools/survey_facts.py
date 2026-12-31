"""Pure survey facts shared with the service through a contract and differential tests.

Scheduling, funding, counters, reviewer affinity and priority stay in the worker.
The service materializes only these facts; direct reads use the same reductions.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from .roadmap_labels import label_key

SPEC = json.loads(Path(__file__).with_name("survey_contract.json").read_text())
CONTRACT = SPEC["id"]


def _reject_constant(value):
    raise ValueError("invalid JSON constant: " + value)


def _json(text):
    return json.loads(text, parse_constant=_reject_constant)


def target_focuses(body):
    out = set()
    for match in re.finditer(SPEC["target_pattern"], body or ""):
        try:
            value = _json(match[1]).get("focus")
            if isinstance(value, str) and value not in ("", "any", "auto"):
                out.add(value)
        except (ValueError, AttributeError):
            pass
    return sorted(out)


def roadmap_focuses(labels, targets=(), branch=""):
    """A PR's roadmap focuses as label keys (`roadmap_labels.label_key`), None when unresolved.

    A key is the area name itself unless the name is too long for a GitHub label, so compare a
    roadmap name with these through `label_key(name)`, or use `in_scope`.
    """
    labels = {label for label in labels if label.startswith("roadmap/")}
    areas = labels - {"roadmap/", "roadmap/none", "roadmap/Unknown"}
    if areas:
        return {label.removeprefix("roadmap/") for label in areas}
    if "roadmap/Unknown" in labels:
        return None
    if "roadmap/none" in labels:
        return set()
    if targets:
        return {label_key(target) for target in targets}
    return None if not labels and branch.startswith("roadmap/") else set()


def in_scope(labels, targets=(), branch="", roadmap="any", skip=()):
    areas = roadmap_focuses(labels, targets, branch)
    # Unassigned maintenance/user PRs remain in the shared pool. Unknown area
    # metadata must not strand work while the labeler catches up.
    if areas is None or not areas:
        return True
    if roadmap not in ("", "any", "auto"):
        return label_key(roadmap) in areas
    return bool(areas - {label_key(area) for area in skip})


def _comment_id(comment):
    value = comment.get("id")
    text = str(value) if isinstance(value, (int, str)) and not isinstance(value, bool) else ""
    return int(text) if re.fullmatch(r"[0-9]+", text) else -1


def scoreboard_order(comment):
    """The newest-first ordering key every scoreboard reader shares with the queue's admission rule.

    The last edit counts, with the creation time standing in when a source omits it. Equal
    timestamps (second resolution) fall to the larger, later-created comment id, so the choice does
    not depend on the order a source happens to return comments in. Only comments without a usable
    id fall through to input position, where the later one wins, as in admission.
    """
    return (comment.get("updated_at") or comment.get("created_at") or "", _comment_id(comment))


def _newest_board(comments):
    """The newest completed scoreboard as (comment, parsed meta), or (None, None)."""
    marked = [
        c
        for _, c in sorted(
            ((index, c) for index, c in enumerate(comments or []) if SPEC["scoreboard"] in (c.get("body") or "")),
            key=lambda item: (scoreboard_order(item[1]), item[0]),
            reverse=True,
        )
    ]
    for c in marked:
        matches = re.findall(SPEC["meta_pattern"], c.get("body") or "")
        try:
            parsed = _json(matches[-1]) if matches else None
        except ValueError:
            continue
        if isinstance(parsed, dict) and parsed.get("mode") != "init":
            return c, parsed
    return None, None


def scoreboard(comments):
    return _newest_board(comments)[1]


def _author(comment):
    """The login of the account that posted `comment`, or None. A board's own `submitted_by` is
    whatever its author wrote; this is who the forge says posted it."""
    user = comment.get("user") if isinstance(comment, dict) else None
    login = user.get("login") if isinstance(user, dict) else None
    return login if isinstance(login, str) and login else None


def newest_contest(comments):
    roots = {}
    for c in comments or []:
        if c.get("in_reply_to_id") is None:
            match = re.search(SPEC["rubric_pattern"], c.get("body") or "")
            if match:
                try:
                    roots[int(c["id"])] = match[1]
                except (ValueError, TypeError):
                    pass
    best = None
    for c in comments or []:
        try:
            rubric = roots.get(int(c.get("in_reply_to_id") or 0))
            cid = int(c.get("id"))
        except (ValueError, TypeError):
            continue
        body = c.get("body") or ""
        if not rubric or "tauceti-reply:" in body or "tauceti-rubric:" in body:
            continue
        if best is None or cid > best["id"]:
            best = {"id": cid, "rubric": rubric, "created_at": c.get("created_at")}
    return best


def compact_meta(meta):
    if meta is None:
        return None
    out = {k: meta[k] for k in SPEC["meta_fields"] if k in meta}
    if isinstance(out.get("runs"), list):
        out["runs"] = [{k: r[k] for k in SPEC["run_fields"] if k in r} for r in out["runs"] if isinstance(r, dict)]
    return out


def rebase_heads(comments):
    heads = []
    for c in comments or []:
        if not isinstance(c, dict) or not isinstance(c.get("body"), str):
            continue
        body = c.get("body") or ""
        if (c.get("user") or {}).get("login") in SPEC["rebase_authors"] and body.startswith(
            "Merge-queue recovery for head `"
        ):
            for line in body.splitlines():
                if match := re.fullmatch(r"<!--tauceti-rebase:v1 ([a-f0-9]{40})-->", line):
                    heads.append(match[1])
    return sorted(set(heads))


def _latest_request(comments):
    """Newest trusted request in chronological comment order, including superseding producers."""
    for comment in reversed(comments or []):
        if not isinstance(comment, dict) or not isinstance(comment.get("body"), str):
            continue
        login = (comment.get("user") or {}).get("login")
        body = comment["body"]
        if login not in SPEC["rebase_authors"] or not body.startswith("Merge-queue recovery for head `"):
            continue
        if login != "tauceti-review-bot[bot]":
            break
        lines = body.splitlines()
        markers = [line for line in lines if line.startswith(
            ("<!--tauceti-deprecation:", "<!--tauceti-import-repair:", "<!--tauceti-import-base:", "<!--tauceti-rebase:")
        )]
        if len(markers) != 2:
            break
        repair = re.fullmatch(r"<!--tauceti-import-repair:v1 ([a-f0-9]{40})-->", markers[0])
        base = re.fullmatch(r"<!--tauceti-import-base:v1 ([a-f0-9]{40})-->", markers[1])
        if repair and base and lines[0].startswith(f"Merge-queue recovery for head `{repair[1][:7]}`:"):
            return "import", repair[1], base[1]
        heads = rebase_heads([comment])
        if len(heads) == 1 and markers[1] == f"<!--tauceti-deprecation:v1 {heads[0]}-->":
            return "deprecation", heads[0], None
        break
    return None, None, None


def latest_import_request(comments, *, base=None):
    """Return the head only when the last authenticated handoff was ours."""
    kind, head, requested_base = _latest_request(comments)
    return head if kind == "import" and (base is None or requested_base == base) else None


def deprecation_repair_finished(comments, head):
    """Only our old authenticated request may clear after a new head passes CI.

    A current-head request from any existing trusted producer takes precedence.
    The caller supplies fresh PR/label/CI state; this function is pure bookkeeping.
    """
    if head in rebase_heads(comments):
        return False
    kind, requested, _ = _latest_request(comments)
    return kind is not None and head != requested


def summarize(issue_comments, review_comments):
    board, meta = _newest_board(issue_comments)
    return {
        "meta": compact_meta(meta),
        # Whose board `meta` is, so a reader that counts only some accounts' boards can tell
        # without the comments. None with no board, or from an index built before the field.
        "meta_author": _author(board),
        "contest": newest_contest(review_comments),
        "rebase_heads": rebase_heads(issue_comments),
    }
