#!/usr/bin/env python3
"""Tests for the roadmap-label classifier.

Run the fast, hermetic checks:

    python3 scripts/test_roadmap_label.py

Optionally replay the whole PR history against a live GitHub (needs `gh` auth and
a TauCetiRoadmap checkout); this is how the classifier was validated and is not
run in CI:

    python3 scripts/test_roadmap_label.py --replay-live \
        --repo TauCetiProject/TauCeti --roadmap-dir /path/to/TauCetiRoadmap
"""

from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys
import tempfile

import roadmap_label as rl

# The canonical roadmap set as of writing; the real code reads this from a
# checkout, but the unit tests pin it so they need no network.
AREAS = {
    "CombinatorialHeegaardFloer", "ConformalMapping", "ContourIntegration",
    "EffectiveBounds", "Exchangeability", "GeometricTopology", "HeegaardFloer",
    "JacobianChallenge",
    "Multiquadratic", "OneParameterSemigroups", "OrthogonalL2Bases", "PDE",
    "ReductiveGroups", "RepresentationTheory", "UniversalCovers",
}

TC = ["TauCeti/Analysis/Foo.lean"]        # an allowed (AI-ownable) math diff
INFRA = ["TauCeti/Foo.lean", ".github/workflows/x.yml"]  # trips the scope guard

# (name, title, body, files, expected_label)
CASES = [
    # 1. explicit declaration is the preferred source --------------------------
    ("explicit area", "refactor: share a proof",
     "Roadmap: ContourIntegration", TC, "roadmap/ContourIntegration"),
    ("explicit none", "refactor: share a general proof",
     "Roadmap: none", TC, "roadmap/none"),
    ("duplicate identical declaration", "refactor: share a proof",
     "Roadmap: PDE\n\nRoadmap: PDE", TC, "roadmap/PDE"),
    ("invalid explicit area", "refactor: share a proof",
     "Roadmap: NotARoadmap", TC, "roadmap/Unknown"),
    ("conflicting declarations", "refactor: share a proof",
     "Roadmap: PDE\nRoadmap: ContourIntegration", TC, "roadmap/Unknown"),
    ("fenced example ignored", "refactor: share a proof",
     "```\nRoadmap: PDE\n```\nRoadmap: ContourIntegration", TC,
     "roadmap/ContourIntegration"),
    ("quoted example ignored", "refactor: share a proof",
     "> Roadmap: PDE\nRoadmap: ContourIntegration", TC,
     "roadmap/ContourIntegration"),

    # 2. target markers and citations are compatibility sources ---------------
    ("target marker", "refactor: share a proof",
     '<!--tauceti-target:v1 {"focus":"PDE","id":"helper"}-->', TC,
     "roadmap/PDE"),
    ("invalid target marker ignored", "refactor: share a proof",
     '<!--tauceti-target:v1 {"focus":"pde-helper","id":"helper"}-->', TC,
     "roadmap/Unknown"),
    ("full path", "feat: add semigroup exponential shifts",
     "It advances TauCetiRoadmap/OneParameterSemigroups/README.md, Part A.", TC,
     "roadmap/OneParameterSemigroups"),
    ("bare README path", "feat(Analysis/Contour): piecewise C1",
     "toward the roadmap (roadmap `ContourIntegration/README.md`: ...).", TC,
     "roadmap/ContourIntegration"),
    ("suggested.lean path", "feat: add quotient comodules",
     "See TauCetiRoadmap/ReductiveGroups/Suggested.lean for the target.", TC,
     "roadmap/ReductiveGroups"),
    ("matching declaration marker and citation", "feat: add theorem",
     'Roadmap: PDE\nTauCetiRoadmap/PDE/README.md\n'
     '<!--tauceti-target:v1 {"focus":"PDE","id":"target"}-->',
     TC, "roadmap/PDE"),
    ("declaration conflicts with citation", "feat: add theorem",
     "Roadmap: PDE\nTauCetiRoadmap/ContourIntegration/README.md",
     TC, "roadmap/Unknown"),
    ("none conflicts with marker", "refactor: general cleanup",
     'Roadmap: none\n<!--tauceti-target:v1 {"focus":"PDE","id":"target"}-->',
     TC, "roadmap/Unknown"),
    ("supplier work names its consumer", "feat: add theorem",
     "Roadmap: ReductiveGroups\nConsumer roadmap: RepresentationTheory\n"
     "It unblocks RepresentationTheory/README.md, Layer 2.\n"
     '<!--tauceti-target:v1 {"focus":"RepresentationTheory","id":"target"}-->',
     TC, "roadmap/ReductiveGroups"),
    ("consumer line excuses only its own area", "feat: add theorem",
     "Roadmap: ReductiveGroups\nConsumer roadmap: RepresentationTheory\n"
     "TauCetiRoadmap/PDE/README.md", TC, "roadmap/Unknown"),
    ("consumer line needs an area declaration", "feat: add theorem",
     "Roadmap: none\nConsumer roadmap: PDE\nTauCetiRoadmap/PDE/README.md",
     TC, "roadmap/Unknown"),
    ("quoted consumer line ignored", "feat: add theorem",
     "Roadmap: ReductiveGroups\n> Consumer roadmap: PDE\nTauCetiRoadmap/PDE/README.md",
     TC, "roadmap/Unknown"),
    ("consumer line with trailing prose ignored", "feat: add theorem",
     "Roadmap: ReductiveGroups\nConsumer roadmap: PDE. The edge runs to PDE/README.md.",
     TC, "roadmap/Unknown"),

    # 3. infra and pin-only overrides ------------------------------------------
    ("infra beats citation", "feat: add roadmap CI",
     "advances TauCetiRoadmap/ContourIntegration/README.md", INFRA, "roadmap/none"),
    ("infra feat (website)", "feat: add site favicon", "", [".github/x", "web/y"],
     "roadmap/none"),
    ("empty diff", "feat: something", "advances TauCetiRoadmap/PDE/README.md", [],
     "roadmap/none"),
    ("pin-only bump", "chore: forward bump", "",
     ["lake-manifest.json", "lean-toolchain"], "roadmap/none"),

    # 4. a title never supplies roadmap evidence -------------------------------
    ("refactor missing attribution", "refactor: move split into Cylinder.lean", "",
     TC, "roadmap/Unknown"),
    ("fix missing attribution", "fix: drop the vacuous coe lemma", "",
     TC, "roadmap/Unknown"),
    ("mathlib bump", "chore: bump mathlib to 40b45a0, fix breaking changes", "",
     ["TauCeti/A.lean", "lake-manifest.json", "lean-toolchain"], "roadmap/Unknown"),

    # 5. missing or ambiguous evidence -> Unknown ------------------------------
    ("feat cites decl not file", "feat(Analysis/Contour): continuous argument lift",
     "Prerequisite for homologyCauchyTheorem (Dixon) and the residue theorem.", TC,
     "roadmap/Unknown"),
    ("feat no roadmap section", "feat: general conditional-expectation helper", "",
     TC, "roadmap/Unknown"),

    # edge: non-canonical area token is ignored (no bogus label) ---------------
    ("unknown area token", "feat: add thing",
     "advances TauCetiRoadmap/NotARoadmap/README.md", TC, "roadmap/Unknown"),
    # edge: two areas cited -> no single roadmap to name, so Unknown -----------
    ("multi-area citation", "feat: add thing",
     "spans TauCetiRoadmap/PDE/README.md and TauCetiRoadmap/Multiquadratic/README.md",
     TC, "roadmap/Unknown"),
]


def run_unit() -> int:
    fails = 0
    for name, title, body, files, expected in CASES:
        got = rl.classify(title, body, files, AREAS)
        ok = got == expected
        fails += not ok
        print(f"  [{'ok' if ok else 'FAIL'}] {name}: {got}"
              + ("" if ok else f"  (expected {expected})"))
    # parse helper spot checks
    assert rl.parse_cited_areas("TauCetiRoadmap/PDE/README.md", AREAS) == {"PDE"}
    assert rl.parse_cited_areas("nothing here", AREAS) == set()
    assert rl.parse_target_areas(
        '<!--tauceti-target:v1 {"focus":"PDE","id":"x"}-->', AREAS
    ) == {"PDE"}
    assert rl.parse_declared_area("Roadmap: EffectiveBounds", AREAS) == (
        True, "EffectiveBounds")
    assert rl.parse_declared_area("nothing here", AREAS) == (False, None)
    assert rl.parse_consumer_areas(
        "Consumer roadmap: PDE\nConsumer roadmap: NotARoadmap\n```\nConsumer roadmap: UniversalCovers\n```",
        AREAS) == {"PDE"}
    assert rl.is_infra(["TauCeti/A.lean"]) is False
    assert rl.is_infra(["scripts/x.sh"]) is True
    assert rl.is_pin_only(["lake-manifest.json", "lean-toolchain"]) is True
    assert rl.is_pin_only(["TauCeti/A.lean", "lake-manifest.json"]) is False

    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        for directory in (
            root / "TauCetiRoadmap" / "ContourIntegration",
            root / "Completed" / "EffectiveBounds",
        ):
            directory.mkdir(parents=True)
            (directory / "README.md").touch()
        # The archive container has a README of its own, but is not an area.
        (root / "Completed" / "README.md").touch()
        assert rl.canonical_areas(root) == {
            "ContourIntegration": "ContourIntegration", "EffectiveBounds": "EffectiveBounds"}

        # A `label` key in metadata.toml shortens the label; the Roadmap: line keeps the name.
        long_name = "QuantitativeOrbitMethodAndMicrolocalAnalysisOnLieGroups"
        for name, label in ((long_name, "QuantOrbitMethodMicrolocalLieGroups"),
                            (long_name + "PartII", None)):
            directory = root / "TauCetiRoadmap" / name
            directory.mkdir()
            (directory / "README.md").touch()
            (directory / "metadata.toml").write_text(
                'topic = "math.RT"\n' + (f'label = "{label}"\n' if label else ""))
        areas = rl.canonical_areas(root)
        assert areas[long_name] == "QuantOrbitMethodMicrolocalLieGroups"
        assert rl.classify("", f"Roadmap: {long_name}", TC, areas) == (
            "roadmap/QuantOrbitMethodMicrolocalLieGroups")
        assert rl.classify("", "Roadmap: ContourIntegration", TC, areas) == (
            "roadmap/ContourIntegration")
        # Only the slugless long name is a problem; its PRs are reported, not labelled.
        problems = rl.label_problems(areas)
        assert list(problems) == [long_name + "PartII"], problems
        assert "set `label`" in problems[long_name + "PartII"]
        # The label description names the full roadmap and fits GitHub's 100 characters.
        _, desc = rl._label_meta("roadmap/QuantOrbitMethodMicrolocalLieGroups", areas)
        assert desc == f"Roadmap: {long_name}", desc
        assert rl._label_meta("roadmap/ContourIntegration", areas)[1] == (
            "PR declares the ContourIntegration roadmap as its primary association")

    # Slug rules: form, length, reserved names, uniqueness ignoring case.
    assert rl.label_problems({"A": "A", "B": "a"}).keys() == {"A", "B"}
    assert rl.label_problems({"A": "none"}).keys() == {"A"}
    assert rl.label_problems({"A": "Good-II", "B": "Good-II-GL2Type", "C": "Good-2"}) == {}
    for bad in ("Bad_Slug", "Bad--II", "Bad-", "-Bad", "2Bad"):
        assert rl.label_problems({"A": bad}).keys() == {"A"}, bad
    assert rl.label_problems({"A": "x" * rl.MAX_SLUG}) == {}
    assert rl.label_problems({"A": "x" * (rl.MAX_SLUG + 1)}).keys() == {"A"}
    assert len(rl.area_label("x" * rl.MAX_SLUG)) == rl.MAX_LABEL == 50
    # A rejected slug never classifies as a label, least of all as roadmap/none or roadmap/Unknown.
    for reserved in ("none", "Unknown", "NONE"):
        areas = {"Algebra": reserved, "PDE": "PDE"}
        for body in ("Roadmap: Algebra", "Roadmap: Algebra\nConsumer roadmap: PDE"):
            assert rl.classify("", body, TC, areas) == rl.UNUSABLE_PREFIX + "Algebra", (reserved, body)
        assert rl.classify("", "Roadmap: PDE", TC, areas) == "roadmap/PDE"
        # The same holds when the area comes from a citation or a target marker.
        for body in ("It advances TauCetiRoadmap/Algebra/README.md.",
                     '<!--tauceti-target:v1 {"focus":"Algebra","id":"x"}-->'):
            assert rl.classify("", body, TC, areas) == rl.UNUSABLE_PREFIX + "Algebra", (reserved, body)

    print(f"\n{len(CASES) - fails}/{len(CASES)} classifier cases passed")
    return 1 if fails else 0


def run_replay(repo: str, roadmap_dir: str) -> int:
    """Replay the whole PR history; report the bucket distribution.

    This is a characterization check (no hard oracle for 700+ PRs): it prints the
    split and asserts only invariants that must always hold -- every label is in
    the known namespace, and any PR reaching outside the allowed path set is
    roadmap/none.
    """
    import pathlib
    areas = rl.canonical_areas(pathlib.Path(roadmap_dir))
    prs = json.loads(subprocess.run(
        ["gh", "pr", "list", "--repo", repo, "--state", "all", "--limit", "5000",
         "--json", "number,title,body,files"],
        check=True, text=True, stdout=subprocess.PIPE).stdout)
    from collections import Counter
    tally: Counter[str] = Counter()
    valid = {rl.NONE_LABEL, rl.UNKNOWN_LABEL} | {rl.area_label(a, areas) for a in areas}
    for p in prs:
        files = [f["path"] for f in p.get("files") or []]
        label = rl.classify(p.get("title") or "", p.get("body") or "", files, areas)
        tally[label] += 1
        assert label in valid, f"#{p['number']}: label {label} outside namespace"
        if rl.is_infra(files):
            assert label == rl.NONE_LABEL, f"#{p['number']}: infra but {label}"
    print(f"replayed {sum(tally.values())} PRs across {len(areas)} roadmaps:")
    for name, n in sorted(tally.items(), key=lambda kv: -kv[1]):
        print(f"  {name:32} {n}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--replay-live", action="store_true")
    ap.add_argument("--repo", default="TauCetiProject/TauCeti")
    ap.add_argument("--roadmap-dir")
    a = ap.parse_args()
    if a.replay_live:
        if not a.roadmap_dir:
            ap.error("--replay-live needs --roadmap-dir")
        return run_replay(a.repo, a.roadmap_dir)
    return run_unit()


if __name__ == "__main__":
    raise SystemExit(main())
