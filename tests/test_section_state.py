"""Contract vectors for the effective section state, each run under many delivery orders."""

import ast
import copy
import itertools
import json
import math
import random
import sys
import unittest
from pathlib import Path

from tauceti_tools.section_state import Spec, carried_texts, effective

MODULE = Path(__file__).parents[1] / "tauceti_tools" / "section_state.py"
VECTORS = json.loads((Path(__file__).parent / "fixtures" / "section_state_vectors.json").read_text())
TOP_LISTS = ("markers", "credit_chains", "assessments", "classifications", "migrations", "evidence")
# Every order is run while the product of the lists' factorials stays within this; beyond it, the
# identity, the full reversal and a seeded sample make up this many orders.
MAX_ORDERS = 720


def slots(records):
    out = [(name,) for name in TOP_LISTS if len(records.get(name) or []) > 1]
    for i, chain in enumerate(records.get("credit_chains") or []):
        if len(chain.get("credits") or []) > 1:
            out.append(("credit_chains", i, "credits"))
    for i, assessment in enumerate(records.get("assessments") or []):
        if len(assessment.get("evidence") or []) > 1:
            out.append(("assessments", i, "evidence"))
    return out


def _length(records, slot):
    node = records
    for part in slot:
        node = node[part]
    return len(node)


def arrange(records, slot_list, perms):
    out = copy.deepcopy(records)
    # Nested lists first, while the outer indices still name the original entries.
    for slot, perm in sorted(zip(slot_list, perms, strict=True), key=lambda sp: -len(sp[0])):
        parent = out
        for part in slot[:-1]:
            parent = parent[part]
        items = parent[slot[-1]]
        parent[slot[-1]] = [items[i] for i in perm]
    out["revisions"] = dict(reversed(list((records.get("revisions") or {}).items())))
    return out


def orders(name, records):
    slot_list = slots(records)
    sizes = [_length(records, s) for s in slot_list]
    total = math.prod(math.factorial(n) for n in sizes)
    if total <= MAX_ORDERS:
        for perms in itertools.product(*(itertools.permutations(range(n)) for n in sizes)):
            yield arrange(records, slot_list, perms)
        return
    yield arrange(records, slot_list, [tuple(range(n)) for n in sizes])
    yield arrange(records, slot_list, [tuple(reversed(range(n))) for n in sizes])
    rng = random.Random(name)
    for _ in range(MAX_ORDERS - 2):
        yield arrange(records, slot_list, [tuple(rng.sample(range(n), n)) for n in sizes])


class ContractVectors(unittest.TestCase):
    def test_every_vector_in_every_delivery_order(self):
        for case in VECTORS["cases"]:
            with self.subTest(case["name"]):
                for records in orders(case["name"], case["records"]):
                    self.assertEqual(effective(case["spec"], records).as_dict(), case["expected"])

    def test_vector_names_are_unique(self):
        names = [case["name"] for case in VECTORS["cases"]]
        self.assertEqual(len(names), len(set(names)))

    def test_one_vector_per_row_of_how_records_combine(self):
        names = {case["name"] for case in VECTORS["cases"]}
        rows = {
            "combine-rejected-evidence-other-evidence-remains",
            "combine-incomplete-at-R-overrides-claims-at-R",
            "combine-confirmation-after-incomplete-keeps-dependants-locked",
            "combine-new-material-after-R-is-due",
            "combine-assessment-before-landing-says-nothing-reject",
            "combine-fingerprint-change-editorial",
            "combine-fingerprint-change-strengthened",
            "combine-not-assessed-neither-accepts-nor-rejects",
            "combine-second-credit-after-expiry-holds-nothing",
        }
        self.assertEqual(rows - names, set())

    def test_a_large_case_is_sampled(self):
        records = {"markers": [{"ref": str(i), "landing": "merged", "verified": True, "partial": False,
                                "fp": "f2", "fp_rule": 1, "reviewer": "reviewer-a"} for i in range(7)]}
        seen = list(orders("large", records))
        self.assertEqual(len(seen), MAX_ORDERS)
        spec = {"key": "Alpha.1.1", "fp": "f2", "fp_rule": 1}
        self.assertEqual({effective(spec, r).basis for r in seen}, {tuple(sorted(f"marker:{i}" for i in range(7)))})


class CarriedTexts(unittest.TestCase):
    def test_agrees_with_the_history_effective_marks_carried(self):
        seen = set()
        for case in VECTORS["cases"]:
            rows = case["records"].get("classifications")
            if not rows:
                continue
            spec = case["spec"]
            current = (spec["fp_rule"], spec["fp"])
            carried = carried_texts(rows, current)
            with self.subTest(case["name"]):
                self.assertIn(current, carried)
                for completion in case["expected"]["history"]:
                    text = (completion["fp_rule"], completion["fp"])
                    self.assertEqual(text in carried, completion["carried"])
                    seen.add(completion["carried"])
        self.assertEqual(seen, {True, False})

    def test_rows_and_text_of_the_wrong_shape_are_refused(self):
        row = {"id": "c1", "kind": "editorial", "from_fp": "f1", "to_fp": "f2", "fp_rule": 1}
        for rows, current in (
            ([dict(row, kind="minor")], (1, "f2")),
            ({"c1": row}, (1, "f2")),
            ([row], ("1", "f2")),
            ([row], (1, "")),
        ):
            with self.subTest(rows=rows, current=current), self.assertRaises(ValueError):
                carried_texts(rows, current)


class Inputs(unittest.TestCase):
    SPEC = {"key": "Alpha.1.1", "fp": "f2", "fp_rule": 1}
    MARKER = {"ref": "7", "landing": "merged", "verified": True, "partial": False, "fp": "f2", "fp_rule": 1,
              "reviewer": "reviewer-a"}

    def test_spec_object_and_mapping_agree(self):
        records = {"markers": [self.MARKER]}
        self.assertEqual(effective(Spec("Alpha.1.1", "f2", 1), records), effective(self.SPEC, records))

    def test_a_record_given_twice_counts_once(self):
        self.assertEqual(effective(self.SPEC, {"markers": [self.MARKER, dict(self.MARKER)]}),
                         effective(self.SPEC, {"markers": [self.MARKER]}))

    def test_one_id_with_two_contents_is_refused(self):
        for records in (
            {"markers": [self.MARKER, dict(self.MARKER, partial=True)]},
            {"assessments": [
                {"id": "a1", "verdict": "rejects", "revision": "r1", "fp": "f2", "fp_rule": 1, "evidence": []},
                {"id": "a1", "verdict": "confirms", "revision": "r1", "fp": "f2", "fp_rule": 1, "evidence": []}]},
            {"credit_chains": [
                {"id": "p1", "fp": "f2", "fp_rule": 1, "state": "live", "credits": [{"id": "c1", "state": "live"}]},
                {"id": "p2", "fp": "f1", "fp_rule": 1, "state": "live", "credits": [{"id": "c1", "state": "live"}]}]},
        ):
            with self.subTest(records=records), self.assertRaises(ValueError):
                effective(self.SPEC, records)

    def test_records_of_the_wrong_shape_are_refused(self):
        for spec, records in (
            ({"key": "Alpha.1.1", "fp": "f2"}, {}),
            (self.SPEC, {"markers": {"ref": "7"}}),
            (self.SPEC, {"markers": [dict(self.MARKER, landing="landed")]}),
            (self.SPEC, {"markers": [dict(self.MARKER, fp_rule="1")]}),
            (self.SPEC, {"assessments": [{"id": "a1", "verdict": "maybe", "revision": "r1", "fp": "f2",
                                          "fp_rule": 1, "evidence": []}]}),
            (self.SPEC, {"classifications": [{"id": "c1", "kind": "minor", "from_fp": "f1", "to_fp": "f2",
                                              "fp_rule": 1}]}),
            (self.SPEC, {"migrations": [{"id": "m1", "evidence": {"kind": "credit", "ref": "c1"}, "fp": "f2",
                                         "fp_rule": 1, "partial": False}]}),
            (self.SPEC, {"revisions": {"r1": "first"}}),
        ):
            with self.subTest(spec=spec, records=records), self.assertRaises(ValueError):
                effective(spec, records)


class Vendorable(unittest.TestCase):
    def test_imports_only_the_standard_library(self):
        tree = ast.parse(MODULE.read_text())
        names = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
                 for alias in node.names}
        names |= {node.module.split(".")[0] for node in ast.walk(tree)
                  if isinstance(node, ast.ImportFrom) and node.module}
        self.assertTrue(all(node.level == 0 for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)))
        self.assertEqual(names - set(sys.stdlib_module_names), set())


if __name__ == "__main__":
    unittest.main()
