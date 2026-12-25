"""Coalesce existing shared-state changes into the batch's retained PR queue."""

import json
import re
import time

from tauceti_tools.github_state import Unavailable


def open_inventory(state):
    """The complete open-PR inventory as ``(revision, {number: head})``."""
    snapshot = state.query('open_prs')
    inventory = snapshot['data']
    if not isinstance(inventory, list):
        raise Unavailable('invalid_open_inventory')
    heads = {}
    for row in inventory:
        if type(row.get('number')) is not int or not isinstance(row.get('headRefOid'), str):
            raise Unavailable('invalid_open_pr')
        heads[str(row['number'])] = row['headRefOid']
    return snapshot.get('checked_revision', snapshot.get('revision')), heads


def seed(state):
    value = state._get('changes', after='0')
    boundary = value.get('revision')
    if type(boundary) is not int or boundary < 0:
        raise Unavailable('invalid_change_boundary')
    revision, heads = open_inventory(state)
    if type(revision) is int:
        boundary = min(boundary, revision)
    return boundary, heads


def stale(state, checkpoint, retained, observed):
    """Retained numbers that are not open PRs, to drop instead of retrying forever.

    Comment changes name issues as well as PRs, and a closed PR's own activity
    names it too. Those numbers enter the queue, but the service never covers an
    issue as a PR, so they would be retried by every batch. A number qualifies
    only when it was retained by an earlier batch with no new activity since
    (the caller's ``retained``), is absent from the open heads, and is absent from a complete open-PR inventory at least as
    new as ``observed``, the boundary through which it was discovered. A missing
    or older inventory drops nothing. Open PRs found this way rejoin the heads,
    so the rotating repair covers them; a wrongly dropped PR returns with its
    next change.
    """
    heads = checkpoint['shared_discovery']['heads']
    unknown = sorted(n for n in retained if str(n) not in heads)
    if not unknown or type(observed) is not int:
        return []
    try:
        revision, inventory = open_inventory(state)
    except Unavailable:
        return []
    if type(revision) is not int or revision < observed:
        return []
    for number in unknown:
        if str(number) in inventory and re.fullmatch('[0-9a-f]{40}', inventory[str(number)]):
            heads[str(number)] = inventory[str(number)]
    return [n for n in unknown if str(n) not in inventory]


def discover(service, checkpoint, policy, *, full=False, repair_limit=50, reasons=None):
    """Publish a boundary only alongside all work discovered through that boundary.

    Returns ``(direct, broad)``, each sorted. ``direct`` holds PRs whose own resources
    changed (header, comments, reviews, files, statuses). ``broad`` holds the remaining
    PRs dirtied only by blanket invalidation: a main move, a policy change or reseed,
    an expired decision, or the rotating repair. A main move or hourly expiry dirties
    every open PR, so callers assess ``direct`` first; otherwise a reviewed PR waits
    behind the whole open inventory.

    A ``reasons`` dict is filled with why each returned PR was queued: ``own``, or
    for broad work the first of ``policy``, ``reseed``, ``main``, ``expiry`` and
    ``rotation`` that applies.
    """
    previous = checkpoint.get('shared_discovery')
    reseed = not previous or full
    # A policy change invalidates every decision but not the journal position, so the
    # PRs that changed since the last boundary are still known and stay direct.
    all_dirty = reseed or previous.get('policy') != policy
    if reseed:
        boundary, heads = seed(service)
        previous = dict(revision=boundary, heads=heads, policy=policy, repair_after=0)
        changed = []
    else:
        heads = dict(previous['heads'])
        try:
            boundary, changed = service.changes(previous['revision'])
        except Unavailable as error:
            if error.reason != 'change_log_gap':
                raise
            boundary, heads = seed(service)
            changed, all_dirty = [], True
    by_head = {}
    for number, head in heads.items():
        by_head.setdefault(head, []).append(int(number))
    dirty = set(map(int, heads)) if all_dirty else set()
    blanket, moved = set(dirty), set()
    direct = set()
    for row in changed:
        kind, identity, parent = row.get('kind'), row.get('id', ''), row.get('parent')
        if kind == 'pr' and identity.isdigit():
            direct.add(int(identity))
        elif kind in {'issue_comments', 'review_comments', 'review_threads', 'reviews', 'files'}:
            if not isinstance(parent, str) or not parent.isdigit():
                # A retired row without its parent cannot be silently omitted.
                boundary, heads = seed(service)
                dirty.update(map(int, heads))
                blanket.update(map(int, heads))
                break
            direct.add(int(parent))
        elif kind == 'status_context':
            direct.update(by_head.get(identity.split(':', 1)[0], []))
        elif kind in {'collection', 'statuses'}:
            operation, _, encoded = identity.partition(':')
            try:
                args = json.loads(encoded)
            except ValueError:
                raise Unavailable('invalid_change_collection') from None
            if operation in {'pr', 'issue_comments', 'review_comments', 'review_threads', 'reviews', 'files'}:
                if str(args.get('number', '')).isdigit():
                    direct.add(int(args['number']))
            elif operation == 'statuses':
                direct.update(by_head.get(args.get('sha'), []))
        elif kind == 'refs' and identity == 'refs/heads/main':
            moved.update(map(int, heads))
    dirty.update(moved)
    decisions = checkpoint.get('decisions', {})
    expired = {int(number) for number, record in decisions.items()
               if record.get('valid_until', 0) <= time.time() and number in heads}
    dirty.update(expired)
    # Rotating repairs bound recovery from missed events without scanning run history.
    numbers = sorted(map(int, heads))
    after = previous.get('repair_after', 0)
    rotating = [n for n in numbers if n > after][:repair_limit]
    if len(rotating) < repair_limit:
        rotating += [n for n in numbers if n <= after][:repair_limit-len(rotating)]
    dirty.update(rotating)
    if reasons is not None:
        before = checkpoint.get('shared_discovery')
        changed_policy = bool(before) and not full and before.get('policy') != policy
        for number in dirty - direct:
            reasons[number] = (('policy' if changed_policy else 'reseed') if number in blanket
                               else 'main' if number in moved else 'expiry' if number in expired
                               else 'rotation')
        reasons.update(dict.fromkeys(direct, 'own'))
    checkpoint['shared_discovery'] = dict(revision=boundary, heads=heads, policy=policy,
                                        repair_after=rotating[-1] if rotating else 0)
    return sorted(direct), sorted(dirty - direct)
