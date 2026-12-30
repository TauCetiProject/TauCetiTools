"""Effective state of one roadmap section, computed from its evidence records.

``effective(spec, records) -> State`` is the one calculation of whether a section is done. Every
reader (the worker choosing sections, roadmap scripts, goal pages) calls it on the same records and
uses its answer as given; none derives a section's state from markers, credits or assessments on
its own. The module uses the standard library only and imports nothing else from this package, so
a repository can vendor this file byte for byte. It reads no file, network, clock or environment:
anything that depends on time (a credit's expiry) arrives already decided in the records, and
library revisions are compared only through the positions the caller supplies.

``spec`` is a mapping with ``key`` (``Area.1.1``), ``fp`` and ``fp_rule`` (the section's current
fingerprint and the rule that produced it), ``archived`` (the roadmap is under ``Completed/``) and
optional ``context``, the digest of the text the section inherits (its roadmap's opening, its layer's
introduction and Dependencies), which rule 2 leaves out of the fingerprint. Contexts are compared as
opaque strings, and only to ask for another audit: a change of context suspends nothing.

``records`` is a mapping of lists of plain mappings, every one about this section, each already
parsed by the code that owns its format. Any list may be absent.

- ``markers``: target markers of pull requests: ``ref`` (the pull request), ``landing`` (``open``,
  ``merged`` or ``closed``), ``verified`` (the landing was verified), ``partial``, optional ``fp``
  and ``fp_rule`` (the text the author worked against), optional ``recovered`` (``{fp, fp_rule}``
  at the recovered authoring revision of a marker that records none), optional ``reviewer`` (the
  reviewer who compared the landing with the whole section), optional ``revision`` (where it landed),
  optional ``context`` (the context the author worked against).
  A marker recorded against a text that editorial changes carry to the current one counts as a
  marker for the current text; a recovered fingerprint must equal the current one.
- ``credit_chains``: one per section-and-fingerprint pair: ``id``, ``fp``, ``fp_rule``, ``state``
  (``none``, ``live``, ``confirmed``, ``expired``, ``withdrawn`` or ``malformed``) and ``credits``,
  each with ``id``, ``state`` (``live``, ``confirmed``, ``expired``, ``unconfirmed`` or
  ``withdrawn``) and optional ``confirmations`` and ``withdrawals`` (record ids), and optional
  ``window_spent``: whether some credit of the chain has ever been ``expired`` or ``unconfirmed``,
  including one since confirmed or withdrawn. Absent, it is read from the credits' states alone; a
  ``false`` beside an expired or unconfirmed credit, or a ``true`` beside a live one, makes the
  chain malformed. The texts that editorial changes carry to the current one share one expiry
  window: once a chain at any of them has spent its window, whatever its pair state now, a live
  credit at another of them holds nothing until it is confirmed. A strengthened text has its own.
- ``assessments``: ``id``, ``verdict`` (``confirms``, ``rejects``, ``incomplete`` or
  ``not-assessed``), ``evidence`` (``[{kind, ref}]``, kind ``marker``, ``credit`` or ``mark``),
  ``revision`` (R), ``fp``, ``fp_rule``, optional ``context``; ``independent`` is accepted and does not change the result.
  A rejection of a piece of evidence stands whatever other assessments say of it, and an
  ``incomplete`` verdict at R stands against any confirmation of material present at R. An
  assessment of the current text decides evidence recorded at an earlier text of the same section.
- ``classifications``: fingerprint changes: ``id``, ``kind`` (``editorial`` or ``strengthened``),
  ``from_fp``, ``to_fp`` and either ``fp_rule`` or ``from_rule`` and ``to_rule``. A bulk entry for a
  whole roadmap is passed as one record per section it covers. A conversion between fingerprint rules
  is an ``editorial`` record from ``from_rule`` to ``to_rule``, the two fingerprints of one text; its
  optional ``context`` is the context of that text, taken for a record at ``from_fp`` that names none.
- ``migrations``: reviewed migrations of old markers and saved marks: ``id``, ``evidence``
  (``{kind, ref}``), ``fp``, ``fp_rule``, ``partial``.
- ``evidence``: facts per piece of evidence (``kind``, ``ref``): ``material_revision`` (the library
  revision at which everything it cites was present), ``validity`` (``current``, ``changed`` or
  ``removed``: whether its declarations still say the same thing) and ``checked_at`` (the revision
  validity was checked at). A marker without one falls back to its ``revision``.
- ``revisions``: ``{revision: position}`` on the library's history; a revision is at or before
  another when its position is not greater. Revisions missing from it are not compared.

The result is a ``State``: ``status`` (``open``, ``in-flight``, ``provisional``, ``done`` or
``held``); ``unlocks_dependants``; ``due_for_audit`` with ``reason``, one of ``REASONS`` (the
first in that order when several apply); ``basis``, the records that decided the result as
``kind:id`` strings; ``due_evidence``, what the audit for that reason should judge (below); and
``history``, completion recorded against fingerprints other than the
current one, each marked ``carried`` when editorial changes lead from that text to the current
one. The result does not depend on the order of any input list. Input that is not of this shape,
or two records with one id and different contents, raise ``ValueError``.

The reasons: ``malformed-chain`` (a credit chain that cannot be read, or whose pair state its
credits do not give), ``conflicting-assessments`` (below), ``unconfirmed-credit`` (a live
credit), ``expired-credit`` (an expired credit, or one recorded after its window),
``unreviewed-marker`` (a full landing with a known basis and no reviewer named),
``unknown-basis-marker``, ``unconverted-record`` (below), ``new-material`` (evidence including
material landed after an ``incomplete`` verdict's revision), ``spec-changed`` (completion against
a text no editorial change carries to the current one), ``declaration-changed``,
``confirmed-credit`` (a confirmed credit no assessment has covered yet) and ``context-changed`` (the
section is done, and every context recorded with what it rests on differs from the current one; of
evidence whose declarations changed, only the confirmations since then are read for this).

Unconverted records. A text whose rule is not the current one, and from which no classification of
either kind leads to a text of the current rule, cannot be compared with the current text. A completed
landing, credit or unreadable chain at such a text, and a verdict on one, count for nothing and make
the section due as ``unconverted-record``, until a conversion is recorded or an assessment of the
current text judges the evidence. A verdict is answered only by later assessments that speak to all
the evidence it names, in the sense below: a confirmation of evidence whose material is not known to
be at or before its revision answers nothing.

Conflicting assessments. Only assessments of the current text, or of a text editorial changes
carry to it, take part. A ``confirms`` and a ``rejects`` or ``incomplete`` dispute each other when
some piece of evidence both name is one both speak to: a confirmation speaks to evidence whose
material is known to be at or before its revision, the other verdicts to evidence whose material
is not known to be after theirs. A disputing pair is settled by a later judgment at revision R:
every piece of evidence either of the two names is named by some assessment at R, R is known to be
strictly after both of their revisions, and the verdicts at R may differ by evidence. An audit that
finds some evidence sufficient and some not writes its judgment as several records at one
revision, so the assessments at R are read together whoever made them: they judged one library
state, and the records do not require one auditor. Assessments at different later revisions do not
combine, since partial re-audits at different times are not one judgment of the whole dispute.
"At R" means the revision id is R, whether or not its position is known; "strictly after" needs
both positions. Both assessments of a settled pair are superseded and dispute nothing further. A
pair settles, and so supersedes, only while neither of its assessments was already superseded at
a revision its other assessment is not known to be strictly before: so an assessment at R does not
reopen a dispute with an assessment the judgment at R settled, and an assessment at R is not
superseded by a later judgment covering such a non-dispute. It still disputes assessments the
judgment did not settle, and a later disagreement with R is a new dispute, settled in turn by a
judgment after it. The section is due as ``conflicting-assessments`` while some disputing pair is
unsettled and has neither assessment superseded, so a judgment that settles an earlier pair also
ends the disputes of the assessments it supersedes without naming their evidence. ``not-assessed`` disputes and settles nothing. The status is unchanged by this: the rejection or ``incomplete`` verdict still
decides.

Due evidence. ``due_evidence`` holds evidence keys in the form assessments name them
(``marker:<ref>``, ``credit:<id>``, ``mark:<ref>``), for the reported reason only, and is empty when
the section is not due. For ``conflicting-assessments`` it is the union of the evidence named by
either assessment of every unsettled disputing pair: a sufficient set to request, since a later
judgment at one revision that names all of it settles them all, not a necessary one. A narrower
judgment may also clear the conflict, when the earlier assessments it supersedes were the only ones
disputing the rest. For ``malformed-chain`` it is the unreadable chains themselves, as ``chain:<id>``, since
their credits cannot be read as evidence. For every other reason it is the evidence whose own state
gives that reason: the live, expired or confirmed credits; the unreviewed or unknown-basis markers
and marks; the evidence with material after an ``incomplete`` verdict's revision; the evidence
completed against a text no editorial change carries to the current one, to be judged against the
current text; and the evidence whose declarations changed or were removed.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

STATUSES = ("open", "in-flight", "provisional", "done", "held")
REASONS = (
    "malformed-chain",
    "conflicting-assessments",
    "unconfirmed-credit",
    "expired-credit",
    "unreviewed-marker",
    "unknown-basis-marker",
    "unconverted-record",
    "new-material",
    "spec-changed",
    "declaration-changed",
    "confirmed-credit",
    "context-changed",
)
VERDICTS = ("confirms", "rejects", "incomplete", "not-assessed")
CREDIT_STATES = ("live", "confirmed", "expired", "unconfirmed", "withdrawn")
PAIR_STATES = ("none", "live", "confirmed", "expired", "withdrawn", "malformed")
EVIDENCE_KINDS = ("marker", "credit", "mark")


@dataclass(frozen=True)
class Spec:
    key: str
    fp: str
    fp_rule: int
    archived: bool = False
    context: str | None = None


@dataclass(frozen=True, order=True)
class Completion:
    fp_rule: int
    fp: str
    evidence: str
    carried: bool


@dataclass(frozen=True)
class State:
    status: str
    unlocks_dependants: bool
    due_for_audit: bool
    reason: str | None
    basis: tuple[str, ...]
    due_evidence: tuple[str, ...]
    history: tuple[Completion, ...]

    def as_dict(self) -> dict:
        out = asdict(self)
        out["basis"] = list(self.basis)
        out["due_evidence"] = list(self.due_evidence)
        out["history"] = [asdict(c) for c in self.history]
        return out


def _need(mapping, name, kind, optional=False):
    if not isinstance(mapping, dict):
        raise ValueError(f"expected a mapping, got {type(mapping).__name__}")
    value = mapping.get(name)
    if value is None and optional:
        return None
    if kind is int:
        ok = isinstance(value, int) and not isinstance(value, bool)
    else:
        ok = isinstance(value, kind) and (kind is not str or value != "")
    if not ok:
        raise ValueError(f"{name!r} must be {'' if not optional else 'absent or '}{kind.__name__}: {mapping!r}")
    return value


def _choice(mapping, name, allowed):
    value = _need(mapping, name, str)
    if value not in allowed:
        raise ValueError(f"{name!r} must be one of {', '.join(allowed)}: {mapping!r}")
    return value


def _version(mapping, fp="fp", rule="fp_rule", optional=False):
    if optional and mapping.get(fp) is None and mapping.get(rule) is None:
        return None
    return (_need(mapping, rule, int), _need(mapping, fp, str))


def _evidence_key(mapping):
    return f"{_choice(mapping, 'kind', EVIDENCE_KINDS)}:{_need(mapping, 'ref', str)}"


def _unique(rows, ident):
    """Rows by id; an id given twice must carry the same record."""
    out = {}
    for row in rows:
        key = ident(row)
        if key in out and out[key] != row:
            raise ValueError(f"two different records share the id {key!r}")
        out[key] = row
    return out


def _rows(records, name):
    rows = records.get(name) or []
    if not isinstance(rows, list):
        raise ValueError(f"{name!r} must be a list")
    return rows


class _Revisions:
    def __init__(self, positions):
        if not isinstance(positions, dict):
            raise ValueError("'revisions' must be a mapping")
        for rev, pos in positions.items():
            if not isinstance(rev, str) or isinstance(pos, bool) or not isinstance(pos, int):
                raise ValueError(f"bad revision position {rev!r}: {pos!r}")
        self.positions = positions

    def at_or_before(self, a, b):
        """True or False when known; None when either revision cannot be placed."""
        if a is None or b is None:
            return None
        if a == b:
            return True
        if a not in self.positions or b not in self.positions:
            return None
        return self.positions[a] <= self.positions[b]


class _Graph:
    """Fingerprint changes. Completion moves only along edges classified editorial and nothing else."""

    def __init__(self, rows, current):
        kinds, ids, contexts = {}, {}, {}
        for row in _unique(rows, lambda r: _need(r, "id", str)).values():
            if row.get("fp_rule") is not None:
                start = end = _need(row, "fp_rule", int)
            else:
                start, end = _need(row, "from_rule", int), _need(row, "to_rule", int)
            edge = ((start, _need(row, "from_fp", str)), (end, _need(row, "to_fp", str)))
            kinds.setdefault(edge, set()).add(_choice(row, "kind", ("editorial", "strengthened")))
            ids.setdefault(edge, set()).add("classification:" + row["id"])
            context = _need(row, "context", str, optional=True)
            if context is not None:
                contexts.setdefault(edge[0], set()).add(context)
        # An edge classified both ways carries nothing.
        self.editorial = {edge for edge, k in kinds.items() if k == {"editorial"}}
        self.cut = {edge for edge in kinds if edge not in self.editorial}
        self.ids = ids
        self.contexts = contexts
        self.current = current
        self.equivalent = self._reach(current, backward=True)
        self.readable = set().union(*(self._reach(v, True, kinds) for v in {current} | {
            v for edge in kinds for v in edge if v[0] == current[0]}))

    def _reach(self, start, backward=False, edges=None):
        seen, todo = {start}, [start]
        while todo:
            node = todo.pop()
            for a, b in self.editorial if edges is None else edges:
                src, dst = (b, a) if backward else (a, b)
                if src == node and dst not in seen:
                    seen.add(dst)
                    todo.append(dst)
        return seen

    def carries(self, version):
        return version in self.equivalent

    def unconverted(self, version):
        """Whether `version` is of another rule and nothing leads from it to a text of the current one."""
        return version is not None and version[0] != self.current[0] and version not in self.readable

    def context(self, version, stated):
        """The context a record at `version` was made in: the one it states, else its conversion's."""
        known = self.contexts.get(version, set()) if stated is None else {stated}
        return next(iter(known)) if len(known) == 1 else None

    def path(self, version):
        """Ids of the editorial classifications that carry `version` to the current text."""
        if version == self.current or not self.carries(version):
            return set()
        ahead = self._reach(version)
        return {i for (a, b) in self.editorial if a in ahead and b in self.equivalent for i in self.ids[(a, b)]}

    def cuts_from(self, versions):
        reach = set()
        for v in versions:
            reach |= self._reach(v)
        return {i for (a, b) in self.cut if a in reach or a in versions for i in self.ids[(a, b)]}


@dataclass
class _Item:
    key: str
    standing: str  # complete | provisional | unknown | lapsed | inert | in-flight
    basis: tuple | None
    support: set
    reason: str | None
    material: str | None = None
    validity: str = "current"
    checked_at: str | None = None
    context: str | None = None


def _pair_overall(states):
    if not states:
        return "none"
    for state in ("confirmed", "live"):
        if state in states:
            return state
    return "expired" if states & {"expired", "unconfirmed"} else "withdrawn"


def _markers(rows, migrations, current):
    items = {}
    for row in _unique(rows, lambda r: "marker:" + _need(r, "ref", str)).values():
        key = "marker:" + row["ref"]
        landing = _choice(row, "landing", ("open", "merged", "closed"))
        verified = _need(row, "verified", bool)
        partial = _need(row, "partial", bool)
        reviewer = _need(row, "reviewer", str, optional=True)
        own = _version(row, optional=True)
        recovered = row.get("recovered")
        recovered = _version(recovered) if recovered is not None else None
        material = _need(row, "revision", str, optional=True)
        if landing == "open" or (landing == "merged" and not verified):
            items[key] = _Item(key, "in-flight", own, {key}, None, material)
        elif landing == "closed" or partial:
            items[key] = _Item(key, "inert", own, {key}, None, material)
        elif own is not None or recovered == current:
            basis = own or recovered
            if reviewer:
                items[key] = _Item(key, "complete", basis, {key}, None, material)
            else:
                items[key] = _Item(key, "provisional", basis, {key}, "unreviewed-marker", material)
        else:
            items[key] = _migrated(key, migrations.get(key, ()), material)
        items[key].context = _need(row, "context", str, optional=True)
    return items


def _migrated(key, migrations, material):
    bases = {m[0] for m in migrations if not m[2]}
    if len(bases) == 1:
        support = {key} | {m[1] for m in migrations if not m[2]}
        return _Item(key, "complete", bases.pop(), support, None, material)
    if not bases and migrations:
        return _Item(key, "inert", None, {key} | {m[1] for m in migrations}, None, material)
    return _Item(key, "unknown", None, {key} | {m[1] for m in migrations}, "unknown-basis-marker", material)


def _credits(rows):
    items, malformed, spent = {}, {}, set()
    for chain in _unique(rows, lambda r: "chain:" + _need(r, "id", str)).values():
        version = _version(chain)
        state = _choice(chain, "state", PAIR_STATES)
        credits = _unique(_rows(chain, "credits"), lambda r: "credit:" + _need(r, "id", str))
        states = {_choice(c, "state", CREDIT_STATES) for c in credits.values()}
        stated = _need(chain, "window_spent", bool, optional=True)
        shown = bool(states & {"expired", "unconfirmed"})
        if (state == "malformed" or state != _pair_overall(states)
                or (stated is False and shown) or (stated and "live" in states)):
            malformed["chain:" + chain["id"]] = version
            continue
        if shown or stated:
            spent.add(version)
        for key, credit in credits.items():
            if key in items:
                raise ValueError(f"{key} appears in two credit chains")
            confirmations = {"confirmation:" + _need({"id": i}, "id", str) for i in _rows(credit, "confirmations")}
            standing, reason = {
                "confirmed": ("complete", "confirmed-credit"),
                "live": ("provisional", "unconfirmed-credit"),
                "expired": ("lapsed", "expired-credit"),
                "unconfirmed": ("lapsed", "expired-credit"),
                "withdrawn": ("inert", None),
            }[credit["state"]]
            support = {key} | (confirmations if standing == "complete" else set())
            items[key] = _Item(key, standing, version, support, reason)
    return items, malformed, spent


def _one_window(credits, spent, graph):
    """The expiry bound is counted once over every text an editorial chain carries to the current one."""
    spent = {version for version in spent if graph.carries(version)}
    for item in credits.values():
        if item.standing == "provisional" and graph.carries(item.basis) and spent - {item.basis}:
            item.standing, item.reason = "lapsed", "expired-credit"


def _apply_facts(items, rows, revisions):
    facts = {}
    for row in rows:
        facts.setdefault(_evidence_key(row), []).append(row)
    for key, group in facts.items():
        item = items.get(key)
        if item is None:
            continue
        materials = {_need(r, "material_revision", str, optional=True) for r in group} - {None}
        if materials:
            item.material = materials.pop() if len(materials) == 1 else None
        checks = [(_choice(r, "validity", ("current", "changed", "removed")) if r.get("validity") else "current",
                   _need(r, "checked_at", str, optional=True)) for r in group]
        bad = [c for c in checks if c[0] != "current"]
        if not bad:
            continue
        # A later check that finds the declarations unchanged again clears an earlier finding.
        cleared = all(
            any(v == "current" and revisions.at_or_before(at, ok) and not revisions.at_or_before(ok, at)
                for v, ok in checks)
            for _, at in bad)
        if cleared:
            continue
        item.validity = "removed" if any(v == "removed" for v, _ in bad) else "changed"
        ats = {at for _, at in bad}
        latest = [a for a in ats if all(revisions.at_or_before(b, a) for b in ats)]
        item.checked_at = latest[0] if len(latest) == 1 else None


def _assessments(rows):
    out = []
    for row in _unique(rows, lambda r: "assessment:" + _need(r, "id", str)).values():
        evidence = row.get("evidence") or []
        if not isinstance(evidence, list):
            raise ValueError(f"'evidence' must be a list: {row!r}")
        out.append({
            "id": "assessment:" + row["id"],
            "verdict": _choice(row, "verdict", VERDICTS),
            "version": _version(row),
            "revision": _need(row, "revision", str),
            "context": _need(row, "context", str, optional=True),
            "evidence": {_evidence_key(e) for e in evidence},
        })
    return out


def _migrations(rows):
    out = {}
    for row in _unique(rows, lambda r: "migration:" + _need(r, "id", str)).values():
        evidence = row.get("evidence")
        key = _evidence_key(evidence if isinstance(evidence, dict) else {})
        if not key.startswith(("marker:", "mark:")):
            raise ValueError(f"a migration applies to a marker or a saved mark: {row!r}")
        out.setdefault(key, []).append((_version(row), "migration:" + row["id"], _need(row, "partial", bool)))
    return out


def carried_texts(classifications: list[dict], current: tuple[int, str]) -> frozenset[tuple[int, str]]:
    """The texts ``(fp_rule, fp)`` that editorial changes carry to ``current``, ``current`` among
    them, as ``effective`` reads ``classifications`` (one section's rows, in its shape)."""
    if (not isinstance(current, tuple) or len(current) != 2
            or isinstance(current[0], bool) or not isinstance(current[0], int)
            or not isinstance(current[1], str) or not current[1]):
        raise ValueError(f"current must be (fp_rule, fp): {current!r}")
    return frozenset(_Graph(_rows({"classifications": classifications}, "classifications"), current).equivalent)


def effective(spec, records) -> State:
    if isinstance(spec, dict):
        spec = Spec(_need(spec, "key", str), _need(spec, "fp", str), _need(spec, "fp_rule", int),
                    bool(_need(spec, "archived", bool, optional=True)), _need(spec, "context", str, optional=True))
    if not isinstance(records, dict):
        raise ValueError("records must be a mapping")
    current = (spec.fp_rule, spec.fp)
    revisions = _Revisions(records.get("revisions") or {})
    graph = _Graph(_rows(records, "classifications"), current)
    migrations = _migrations(_rows(records, "migrations"))
    items = _markers(_rows(records, "markers"), migrations, current)
    credits, malformed, spent = _credits(_rows(records, "credit_chains"))
    _one_window(credits, spent, graph)
    items.update(credits)
    for key in migrations:
        if key.startswith("mark:"):
            items[key] = _migrated(key, migrations[key], None)
    assessments = _assessments(_rows(records, "assessments"))
    for a in assessments:
        for key in a["evidence"]:
            if key.startswith("mark:") and key not in items:
                items[key] = _Item(key, "unknown", None, {key}, "unknown-basis-marker")
    _apply_facts(items, _rows(records, "evidence"), revisions)

    found = {"count": set(), "hold": set(), "in-flight": set(), "due": set(), "none": set()}
    decided, history, due_evidence, contexts = set(), [], {}, {}
    for item in items.values():
        kind, support, due, deciders = _judge(item, assessments, graph, revisions, history)
        found[kind] |= support
        if kind == "count":
            contexts[item.key] = _contexts(item, support, assessments, graph, revisions)
        decided |= deciders
        for reason in due:
            due_evidence.setdefault(reason, set()).add(item.key)
    counted, holding, in_flight = found["count"], found["hold"], found["in-flight"]

    held = {key for key, version in malformed.items() if graph.carries(version)}
    if held:
        due_evidence["malformed-chain"] = held
    disputed = _conflicting(assessments, items, graph, revisions)
    if disputed:
        due_evidence["conflicting-assessments"] = disputed
    unread = [a["evidence"] for a in _unconverted(assessments, items, graph, revisions)]
    chains = {key for key, version in malformed.items() if graph.unconverted(version)}
    if unread or chains:
        due_evidence.setdefault("unconverted-record", set()).update(chains, *unread)
    known = set().union(*contexts.values())
    if spec.context is not None and known and spec.context not in known:
        due_evidence["context-changed"] = set(contexts)
    earlier = {(c.fp_rule, c.fp) for c in history if not c.carried}
    if spec.archived:
        status, basis = "done", {"archived"}
    elif counted:
        status, basis = "done", counted
    elif held:
        status, basis = "held", held
    elif holding:
        status, basis = "provisional", holding
    elif in_flight:
        status, basis = "in-flight", in_flight
    else:
        status, basis = "open", decided | found["due"] | graph.cuts_from(earlier)
    if spec.archived:
        due_evidence = {}
    reason = next((r for r in REASONS if r in due_evidence), None)
    return State(status, status == "done", reason is not None, reason, tuple(sorted(basis)),
                 tuple(sorted(due_evidence.get(reason, ()))), tuple(sorted(set(history))))


def _speaks(assessment, item, revisions):
    """Whether `assessment` judges the evidence `item` (None when no record describes it) that it names:
    a confirmation when the material is known to be at or before its revision, another verdict unless
    the material is known to be after it."""
    known = revisions.at_or_before(item.material if item else None, assessment["revision"])
    return known is True if assessment["verdict"] == "confirms" else known is not False


def _upheld(item, confirms, revisions):
    """Those of `confirms` made since the declarations of `item` changed: all of them when none did."""
    return [a for a in confirms
            if item.validity == "current" or revisions.at_or_before(item.checked_at, a["revision"])]


def _contexts(item, support, assessments, graph, revisions):
    """The contexts recorded with what makes `item` count: its own when it is complete for the current
    text, and those of the confirmations in `support`. A change of its declarations leaves only the
    confirmations made since."""
    confirms = _upheld(item, [a for a in assessments if a["id"] in support], revisions)
    found = {graph.context(a["version"], a["context"]) for a in confirms}
    if item.validity == "current" and item.standing == "complete" and graph.carries(item.basis):
        found.add(graph.context(item.basis, item.context))
    return found - {None}


def _unconverted(assessments, items, graph, revisions):
    """The verdicts on texts of another rule that nothing converts, less those that verdicts on the
    current text, at no earlier a revision, answer by judging all the evidence they name. A verdict
    that names no evidence is answered by one that judges some, or finds the section incomplete."""
    judged = [(a, {key for key in a["evidence"] if _speaks(a, items.get(key), revisions)})
              for a in assessments if graph.carries(a["version"]) and a["verdict"] != "not-assessed"]
    out = []
    for a in assessments:
        if a["verdict"] == "not-assessed" or not graph.unconverted(a["version"]):
            continue
        later = [keys for c, keys in judged if (keys or c["verdict"] == "incomplete")
                 and revisions.at_or_before(a["revision"], c["revision"])]
        if not later or a["evidence"] - set().union(*later):
            out.append(a)
    return out


def _judge(item, assessments, graph, revisions, history):
    """One piece of evidence: (count | hold | due | none | in-flight, support, due reasons, deciders)."""
    if item.standing == "in-flight":
        return "in-flight", {item.key}, set(), set()
    if item.standing == "inert":
        return "none", set(), set(), set()
    naming = [a for a in assessments if item.key in a["evidence"]]

    def before(a):
        return revisions.at_or_before(item.material, a["revision"])

    # An assessment judges the text it names and every text an editorial change carries it to.
    current = [a for a in naming if graph.carries(a["version"])]
    rejects = [a for a in current if a["verdict"] == "rejects" and before(a) is not False]
    confirms = [a for a in current if a["verdict"] == "confirms" and before(a)]
    covering = [a for a in assessments if a["verdict"] == "incomplete" and graph.carries(a["version"])]
    overridden = [a for a in covering if before(a)]
    after = [a for a in covering if not before(a)]

    _record_history(item, naming, assessments, graph, before, history)

    if rejects:
        return "none", set(), set(), {a["id"] for a in rejects}
    restored = item.validity == "current" or _upheld(item, confirms, revisions)
    due = {item.key}
    if not restored:
        outcome, support, reason = "due", due, "declaration-changed"
    elif confirms:
        support = item.support | {a["id"] for a in confirms}
        for a in confirms:
            support |= graph.path(a["version"])
        outcome, reason = "count", None
    elif item.standing == "complete" and graph.carries(item.basis):
        outcome, support, reason = "count", item.support | graph.path(item.basis), item.reason
    elif item.standing == "provisional" and graph.carries(item.basis):
        outcome, support, reason = "hold", item.support | graph.path(item.basis), item.reason
    elif item.standing == "unknown":
        outcome, support, reason = "hold", set(item.support), item.reason
    elif item.standing == "lapsed" and graph.carries(item.basis):
        outcome, support, reason = "due", due, item.reason
    elif graph.unconverted(item.basis):
        outcome, support, reason = "due", due, "unconverted-record"
    elif item.standing == "complete":
        outcome, support, reason = "due", due, "spec-changed"
    else:
        outcome, support, reason = "none", set(), None

    deciders = {a["id"] for a in overridden}
    if overridden:
        return "none", set(), set(), deciders
    if after and not confirms and outcome in ("count", "hold"):
        return "hold", support | {a["id"] for a in after}, {reason, "new-material"} - {None}, set()
    return outcome, support, {reason} - {None}, set()


def _conflicting(assessments, items, graph, revisions):
    """The evidence named by every unsettled pair of a confirms and a rejects or incomplete verdict."""
    decided = [a for a in assessments if a["verdict"] != "not-assessed" and graph.carries(a["version"])]

    def later(s, a):
        return bool(revisions.at_or_before(a["revision"], s["revision"])) and not revisions.at_or_before(
            s["revision"], a["revision"])

    named = {}
    for a in decided:
        named.setdefault(a["revision"], set()).update(a["evidence"])

    def settles(revision, pair):
        c, x = pair
        return (named[revision] >= c["evidence"] | x["evidence"]
                and later({"revision": revision}, c) and later({"revision": revision}, x))

    pairs = [(c, x) for c in decided if c["verdict"] == "confirms"
             for x in decided if x["verdict"] != "confirms"
             and any(_speaks(c, items.get(key), revisions) and _speaks(x, items.get(key), revisions)
                     for key in c["evidence"] & x["evidence"])]
    memo = {}

    def active(pair):
        # A pair consults only pairs settled at an R its other member is not strictly before, and
        # those lie wholly before R: among placed revisions the recursion descends and ends.
        ident = (pair[0]["id"], pair[1]["id"])
        if ident not in memo:
            memo[ident] = not any(
                m in other and settles(r, other) and not later({"revision": r}, o) and active(other)
                for m, o in (pair, pair[::-1]) for other in pairs if other is not pair for r in named)
        return memo[ident]

    superseded = {a["id"] for pair in pairs if active(pair) and any(settles(r, pair) for r in named)
                  for a in pair}
    return {key for pair in pairs if not any(settles(r, pair) for r in named)
            and pair[0]["id"] not in superseded and pair[1]["id"] not in superseded
            for key in pair[0]["evidence"] | pair[1]["evidence"]}


def _record_history(item, naming, assessments, graph, before, history):
    versions = set()
    if item.standing == "complete" and item.basis is not None:
        versions.add(item.basis)
    versions |= {a["version"] for a in naming if a["verdict"] == "confirms" and before(a)}
    for version in versions - {graph.current}:
        refused = any(a["version"] == version and (
            (a["verdict"] == "rejects" and item.key in a["evidence"] and before(a) is not False)
            or (a["verdict"] == "incomplete" and before(a)))
            for a in assessments)
        if not refused:
            history.append(Completion(version[0], version[1], item.key, graph.carries(version)))
