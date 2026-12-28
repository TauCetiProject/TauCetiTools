"""Exercise D through the same status reconciler that owns lifecycle labels."""

import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import yaml

from tauceti_tools.survey_facts import deprecation_repair_finished, latest_import_request

ASSETS = Path(__file__).resolve().parents[1] / "tauceti_tools/assets"
sys.path.insert(0, str(ASSETS / "scripts/pr_status"))
import import_status  # noqa: E402
import readiness  # noqa: E402

BOT = {"__typename": "Bot", "login": "tauceti-review-bot"}
REPO = "TauCetiProject/TauCeti"
HEAD, OLD = "a" * 40, "b" * 40
ADD = {"__typename": "LabeledEvent", "actor": BOT, "label": {"name": "needs-rebase"}}
REMOVE = {"__typename": "UnlabeledEvent", "label": ADD["label"]}


def request(head):
    return {"__typename": "IssueComment", "author": BOT, "body": (
        f"Merge-queue recovery for head `{head[:7]}`: stale import after a clean merge.\n"
        f"<!--tauceti-import-repair:v1 {head}-->\n"
        f"<!--tauceti-import-base:v1 {'c' * 40}-->")}


def timeline(*events):
    contexts = [dict(context=k, state="SUCCESS") for k in ("build", "scope", "bump-guard")]
    commit = dict(oid=HEAD, status=dict(contexts=contexts))
    return dict(number=7, state="OPEN", isDraft=False, headRefOid=HEAD, baseRefName="main", baseRefOid=OLD,
                mergeable="MERGEABLE", labels=dict(nodes=[ADD["label"]], pageInfo=dict(hasNextPage=False)),
                commits=dict(nodes=[dict(commit=commit)]),
                timelineItems=dict(nodes=events))


class ImportStatus(unittest.TestCase):
    def test_generic_templates_preserve_label_events_without_tau_ceti_triggers(self):
        yml = ASSETS / "project/.github/workflows/pr-status.yml"
        doc = yaml.safe_load(yml.read_text())
        events = doc[True]
        self.assertTrue({"labeled", "unlabeled"} <= set(events["pull_request_target"]["types"]))
        self.assertTrue({"created", "edited"} <= set(events["issue_comment"]["types"]))
        job = doc["jobs"]["reconcile"]
        self.assertNotIn("tauceti-import-repair", job["if"])
        sweep = yaml.safe_load(yml.with_name("merge-conflicts.yml").read_text())
        self.assertNotIn("push", sweep[True])
        self.assertEqual(job["concurrency"]["group"], "pr-status")
        step = next(s for s in job["steps"] if s.get("name") == "Reconcile PR status labels")
        self.assertIn("github.event.issue.number", step["env"]["PR"])
        self.assertIn('--pr "$PR"', step["run"])

    def test_only_latest_trusted_unambiguous_request_counts(self):
        comment = dict(user=dict(login="tauceti-review-bot[bot]"), body=request(OLD)["body"])
        duplicate = comment["body"] + f"\n<!--tauceti-import-repair:v1 {OLD}-->"
        self.assertEqual(latest_import_request([comment]), OLD)
        self.assertIsNone(latest_import_request([comment], base=HEAD))
        self.assertFalse(deprecation_repair_finished([comment], OLD))
        for body in [duplicate, comment["body"] + f"\n<!--tauceti-deprecation:v1 {OLD}-->",
                     comment["body"] + f"\n<!--tauceti-rebase:v1 {OLD}-->",
                     comment["body"].replace(OLD, HEAD),
                     comment["body"].replace("import-base", "invalid-base"),
                     comment["body"].replace("import-repair", "unrelated")]:
            history = [comment, dict(comment, body=body)]
            self.assertIsNone(latest_import_request(history))
            self.assertFalse(deprecation_repair_finished(history, HEAD))

    def test_manual_replacement_unknown_provenance_and_new_queue_handoff_block_cleanup(self):
        manual = dict(ADD, actor=dict(__typename="User", login="someone"))
        queue = dict(request(OLD), author=dict(__typename="Bot", login="tauceti-queue"))
        invalid = [timeline(ADD), timeline(request(OLD), manual),
                   timeline(request(OLD), ADD, REMOVE, manual),
                   timeline(request(OLD), ADD, REMOVE, ADD), timeline(request(OLD), ADD, queue),
                   timeline(request(OLD), ADD, request(HEAD)), timeline(request(OLD), ADD, None)]
        valid = timeline(request(OLD), ADD)
        invalid += [dict(valid, **change) for change in (
            dict(isDraft=True), dict(mergeable="UNKNOWN"), dict(headRefOid=OLD),
            dict(commits=dict(nodes=[dict(commit=dict(oid=HEAD, status=None))])),
            dict(labels=dict(nodes=[], pageInfo=dict(hasNextPage=True))),
            dict(labels=dict(nodes=[ADD["label"], {"name": "bors-staging"}], pageInfo=dict(hasNextPage=False))))]
        for pr in invalid:
            with self.subTest(pr=pr), patch.object(readiness, "graphql", return_value=pr):
                self.assertFalse(import_status.owns_label(7, HEAD, REPO, clearing=True))
        with patch.object(readiness, "graphql", return_value=timeline(request(HEAD), ADD)):
            self.assertTrue(import_status.owns_label(7, HEAD, REPO))
            self.assertFalse(import_status.owns_label(7, HEAD, REPO, clearing=True))

    def test_explicit_withdrawal_is_distinct_from_missing_history(self):
        manual = dict(ADD, actor=dict(__typename="User", login="someone"))
        for events, withdrawn in [
                ([request(HEAD), ADD, REMOVE, manual], True), ([request(HEAD), ADD], False),
                ([request(HEAD), ADD, REMOVE, request(HEAD), ADD], False), ([], False)]:
            with patch.object(readiness, "graphql", return_value=timeline(*events)):
                self.assertEqual(import_status.withdrawn(7, HEAD, REPO), withdrawn)

    def test_live_import_request_prevents_new_readiness_only_on_the_exact_pair(self):
        comment = dict(user=dict(login="tauceti-review-bot[bot]"), body=request(HEAD)["body"])
        for base, labels, expected in [
                ("c" * 40, ["needs-rebase"], "awaiting-author"),
                (OLD, ["needs-rebase"], "ready-to-merge"),
                ("c" * 40, [], "ready-to-merge"),
                ("c" * 40, ["needs-rebase", "ready-to-merge"], "ready-to-merge"),
                ("c" * 40, ["needs-rebase", "self-tested"], "ready-to-merge"),
                ("c" * 40, ["needs-rebase", "bors-staging"], "ready-to-merge")]:
            current = dict(number=7, state="open", head=dict(sha=HEAD), base=dict(ref="main", sha=base),
                           draft=False, labels=[dict(name=label) for label in labels], mergeable=True)
            with patch.object(readiness, "graphql", return_value=timeline(request(HEAD), ADD)), \
                 patch.object(readiness, "evidence", return_value=(current, [comment], {})), \
                 patch("tauceti_tools.self_tested.requested", return_value=False), \
                 patch.object(readiness, "classify", return_value=dict(category="ready-to-merge", eligible=True)), \
                 patch.object(readiness, "sweep_engine", return_value=Mock(KEEP_LABELS=set())), \
                 patch.object(readiness.core, "gh_api", return_value=OLD):
                result = readiness.assess(7, REPO)
            self.assertEqual(result["category"], expected)
            self.assertEqual(result["eligible"], expected == "ready-to-merge")

    def test_inline_bump_guard_is_not_a_published_status_change(self):
        current = dict(number=7, state="open", head=dict(sha=HEAD), base=dict(ref="main", sha=OLD),
                       draft=False, labels=[ADD["label"], dict(name="self-tested")], mergeable=True)
        reads = [(current, [], {}), (current, [], {})]
        with patch.object(readiness, "evidence", side_effect=reads), \
             patch.object(readiness.core, "gh_api", return_value=OLD), \
             patch.object(readiness, "sweep_engine", return_value=Mock(KEEP_LABELS=set())), \
             patch.object(readiness, "diff_engine") as engine, \
             patch.object(readiness, "diff_guards", return_value=([], "")), \
             patch("tauceti_tools.self_tested.requested", return_value=True), \
             patch("self_tested.reconcile", return_value=True), \
             patch.object(readiness, "classify", return_value=dict(category="ready-to-merge", eligible=True)) as check:
            engine.return_value.git_diff.return_value = ["lean-toolchain"]
            self.assertTrue(readiness.assess(7, REPO)["eligible"])
            self.assertEqual(check.call_args.args[2]["bump-guard"], "success")
            self.assertEqual(reads[0][2], {})

    def test_manual_relabel_cannot_revive_cached_green_after_rerun(self):
        manual = dict(ADD, actor=dict(__typename="User", login="someone"))
        live = timeline(request(HEAD), ADD, REMOVE, manual)
        live["baseRefOid"] = "c" * 40
        expected = ("c" * 40, {"needs-rebase"}, {"build": "success", "scope": "success", "bump-guard": "success"})
        with patch.object(readiness, "graphql", return_value=live):
            self.assertTrue(import_status.withdrawn(7, HEAD, REPO, expected=expected))
            live["commits"]["nodes"][0]["commit"]["status"]["contexts"][0]["state"] = "FAILURE"
            self.assertFalse(import_status.withdrawn(7, HEAD, REPO, expected=expected))

    def test_reconciler_verifies_label_actor_and_latest_ci_on_new_head(self):
        comment = dict(user=dict(login="tauceti-review-bot[bot]"), body=request(OLD)["body"])
        current = dict(number=7, state="open", head=dict(sha=HEAD), base=dict(ref="main", sha=OLD),
                       draft=False, labels=[ADD["label"]], mergeable=True)
        checks = dict(build="success", scope="success", **{"bump-guard": "success"})
        for actor, red, live_red in [(BOT, False, False), (BOT, True, False), (BOT, False, True),
                                     (dict(__typename="User", login="other"), False, False)]:
            latest = dict(checks, build="failure" if red else "success")
            live = timeline(request(OLD), dict(ADD, actor=actor))
            if live_red:
                live["commits"]["nodes"][0]["commit"]["status"]["contexts"][0]["state"] = "FAILURE"
            reads = [(current, [comment], checks), (current, [comment], latest)]
            with patch.object(readiness, "evidence", side_effect=reads), \
                 patch.object(readiness, "classify", return_value=dict(category="ready-to-merge", eligible=True)), \
                 patch.object(readiness, "sweep_engine", return_value=Mock(KEEP_LABELS=set())), \
                 patch.object(readiness.core, "gh_api", return_value=OLD), \
                 patch.object(readiness, "graphql", return_value=live):
                result = readiness.assess(7, REPO)
            self.assertEqual(result.get("clear_deprecation_request", False), actor == BOT and not (red or live_red))
            self.assertEqual(result["eligible"], not (red or live_red))
            if red or live_red:
                self.assertEqual(result["category"], "awaiting-CI")


if __name__ == "__main__":
    unittest.main()
