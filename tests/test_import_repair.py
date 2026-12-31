"""Exercise the sweep and the worker's shared request parser together."""

import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from tauceti_tools.survey_facts import deprecation_repair_finished, latest_import_request, rebase_heads

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tauceti_tools/assets/scripts/pr_status"))
import conflicts  # noqa: E402

from tauceti_tools.queue_guard import Snapshot  # noqa: E402


class ImportRepair(unittest.TestCase):
    def setUp(self):
        self.row = conflicts._row(dict(number=7, mergeable="MERGEABLE", baseRefName="main",
                                       headRefOid="a" * 40, baseRefOid="b" * 40, isDraft=False,
                                       author={"login": "Worker"}, headRepositoryOwner={"login": "worker"}))
        self.posts, self.comments = [], []
        self.queue = self.enterContext(patch("tauceti_tools.queue_guard.snapshot",
                                            return_value=Snapshot(frozenset(), float("inf"))))
        self.owns = self.enterContext(patch("import_status.owns_label", return_value=True))
        workflow = "TauCetiProject/TauCeti/.github/workflows/merge-conflicts.yml@refs/heads/main"
        self.enterContext(patch.dict(os.environ, STALE_IMPORT_REPAIR_AUTHORS="other, WORKER",
                                    GITHUB_WORKFLOW_REF=workflow))
        self.enterContext(patch.object(conflicts, "_gh", self.gh))
        self.fresh = self.enterContext(patch.object(conflicts, "prs_by_number", return_value=[self.row]))
        self.scan = self.enterContext(patch.object(conflicts.stale_imports, "scan",
                                                  return_value={7: [("TauCeti/P.lean", "TauCeti.Old")]}))

    def gh(self, args):
        if "PATCH" in args:
            self.comments[-1]["body"] = args[-1].removeprefix("body=")
            self.posts.append(args)
            return ""
        if "POST" not in args:
            return json.dumps([self.comments]) if "--slurp" in args else ""
        self.posts.append(args)
        if args[3].endswith("/comments"):
            self.comments.append(dict(id=22, user={"login": "tauceti-review-bot[bot]"},
                                      body=args[-1].removeprefix("body=")))
        return ""

    def run_sweep(self):
        conflicts.warn_stale_imports([self.row], dry_run=False)

    def test_request_is_authenticated_and_head_bound(self):
        self.run_sweep()
        self.assertEqual(len(self.posts), 2)
        self.assertTrue(self.posts[0][3].endswith("/comments"))
        self.assertEqual(self.posts[1][-1], "labels[]=needs-rebase")
        self.assertFalse(rebase_heads(self.comments))  # legacy workers must ignore it
        self.assertEqual(latest_import_request(self.comments), "a" * 40)
        self.assertFalse(deprecation_repair_finished(self.comments, "a" * 40))
        self.assertTrue(deprecation_repair_finished(self.comments, "c" * 40))
        forged = dict(self.comments[0], user={"login": "someone"})
        self.assertFalse(rebase_heads([forged]))
        self.assertFalse(deprecation_repair_finished([forged], "c" * 40))

    def test_fresh_checks_guard_both_writes(self):
        for change in (dict(head_oid="d" * 40), dict(base_oid="d" * 40), dict(owner="other"),
                       dict(draft=True), dict(conflicting=None), dict(labels=["hold"]),
                       dict(labels=["ready-to-merge"]), dict(labels=["bors-staging"]),
                       dict(labels=["dont-repair-in-queue"]), dict(labels=["needs-rebase"])):
            for after in (False, True):
                with self.subTest(change=change, after=after):
                    self.comments.clear()
                    self.posts.clear()
                    self.fresh.side_effect = ([[self.row]] if after else []) + [[dict(self.row, **change)]]
                    self.run_sweep()
                    self.assertEqual(len(self.posts), int(after))

    def test_retry_requires_a_new_finding_and_does_not_duplicate_comment(self):
        self.fresh.side_effect = [[self.row], []]
        self.run_sweep()
        self.assertEqual(len(self.posts), 1)
        self.fresh.side_effect = None
        self.scan.return_value = {}
        self.run_sweep()
        self.assertEqual(len(self.posts), 1)
        self.scan.return_value = {7: [("TauCeti/P.lean", "TauCeti.Old")]}
        self.run_sweep()
        self.assertEqual(len(self.comments), 1)
        self.assertEqual(self.posts[-1][-1], "labels[]=needs-rebase")

    def test_new_head_can_renew_only_our_previous_request(self):
        self.row["labels"] = ["needs-rebase"]
        self.run_sweep()
        self.assertFalse(self.posts)
        self.row["labels"] = []
        self.run_sweep()
        self.row.update(labels=["needs-rebase"], head_oid="c" * 40)
        self.run_sweep()
        self.run_sweep()
        self.assertEqual(len(self.posts), 3)
        self.assertEqual([latest_import_request([c]) for c in self.comments], ["a" * 40, "c" * 40])
        self.comments.append(dict(user={"login": "tauceti-queue[bot]"}, body=(
            "Merge-queue recovery for head `ddddddd`\n<!--tauceti-rebase:v1 " + "d" * 40 + "-->")))
        self.row["head_oid"] = "e" * 40
        self.run_sweep()
        self.assertEqual(len(self.posts), 3)
        self.assertFalse(deprecation_repair_finished(self.comments, "e" * 40))

    def test_respect_explicit_removal_and_default_advisory_for_ready(self):
        self.run_sweep()
        self.owns.return_value = False
        self.run_sweep()
        self.assertEqual(len(self.posts), 2)
        self.row.update(labels=["ready-to-merge"], head_oid="d" * 40)
        self.run_sweep()
        self.assertEqual(len(self.posts), 3)
        self.assertFalse(latest_import_request([self.comments[-1]]))

    def test_prior_queue_recovery_retains_advisory_only(self):
        for kind in ("rebase", "merge-stalled"):
            self.comments[:] = [dict(user={"login": "tau-ceti-bors[bot]"}, body=(
                f"Merge-queue recovery for head `ddddddd`\n<!--tauceti-{kind}:v1 {'d'*40}-->"))]
            self.posts.clear()
            self.run_sweep()
            self.assertEqual(len(self.posts), 1)
            self.assertFalse(latest_import_request(self.comments))
            self.assertIn("<!--tauceti-stale-imports:", self.posts[0][-1])

    def test_waiting_expired_and_dry_run(self):
        conflicts.warn_stale_imports([self.row], dry_run=True)
        self.queue.assert_not_called()
        self.queue.return_value = Snapshot({7}, float("inf"))
        self.run_sweep()
        self.assertFalse(self.posts)
        self.queue.return_value = Snapshot(set(), 0)
        self.run_sweep()
        self.assertEqual(len(self.posts), 1)
        self.assertFalse(rebase_heads(self.comments))

    def test_refresh_base_without_duplicate_and_respect_external_label(self):
        self.run_sweep()
        self.row.update(labels=["needs-rebase"], base_oid="d" * 40)
        self.owns.return_value = False
        self.run_sweep()
        self.assertEqual(len(self.posts), 2)
        self.owns.return_value = True
        self.run_sweep()
        self.run_sweep()
        self.assertEqual(len(self.posts), 3)
        self.assertEqual(self.posts[-1][2], "PATCH")
        self.assertIn("<!--tauceti-import-base:v1 " + "d" * 40 + "-->", self.comments[0]["body"])

    def test_advisory_only_without_owner_or_opt_in(self):
        for change in (dict(author=None), dict(author="unknown", owner="unknown"), dict(owner="other")):
            self.assertFalse(conflicts.repair_candidate(dict(self.row, **change)))
        with patch.dict(os.environ, STALE_IMPORT_REPAIR_AUTHORS=""):
            self.run_sweep()
        self.assertEqual(len(self.posts), 1)
        self.assertFalse(rebase_heads(self.comments))


if __name__ == "__main__":
    unittest.main()
