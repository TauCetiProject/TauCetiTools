#!/usr/bin/env python3
"""Tests for the housekeeping job that retires long-red PRs.

This file closes other people's work, so the cases worth pinning are the ones where it would close
something it should not: a PR whose build has since gone green, a draft, one a human has asked to
keep, or one whose timeline and label list disagree.

The `red` job exists because every other job here reads the review scoreboard, and a PR that never
went green never reached review and never got one. #1556 sat red for four weeks with zero
scoreboards and nothing in this file could see it. Its clock is the current `ci-failed` spell
rather than `updatedAt`, because `updatedAt` bumps on any comment or label -- on #1556 the conflict
bot's notice reset the stale timer three weeks after the last human touch.

Pure logic; no network. Run: python3 scripts/test_housekeeping.py
"""

import datetime
import os
import unittest
import unittest.mock
from unittest.mock import patch

os.environ.setdefault("REPO", "example/project")
os.environ.setdefault("GH_TOKEN", "unused-in-tests")

import housekeeping as hk  # noqa: E402

UTC = datetime.timezone.utc


def at(day, hour=0):
    return f"2026-08-{day:02d}T{hour:02d}:00:00Z"


def labeled(day, name="ci-failed", hour=0):
    return {"event": "labeled", "created_at": at(day, hour), "label": {"name": name}}


def unlabeled(day, name="ci-failed", hour=0):
    return {"event": "unlabeled", "created_at": at(day, hour), "label": {"name": name}}


def setUpModule():
    # A listing the test forgot to stub must fail here, not reach GitHub.
    network = patch.object(hk.subprocess, "run", side_effect=AssertionError("unexpected network"))
    network.start()
    unittest.addModuleCleanup(network.stop)


def labelled(prs, label=None):
    """What `open_prs` returns from `prs`: all of them, or those the server-side label filter keeps."""
    return [p for p in prs if label is None or hk.has_label(p, label)]


def node(number, labels=("awaiting-author",), updated="2020-01-01T00:00:00Z", typename="User"):
    return {"number": number, "isDraft": False, "updatedAt": updated, "headRefName": f"pr-{number}",
            "headRefOid": "a" * 40, "body": "",
            "author": {"__typename": typename, "login": "someone"},
            "headRepositoryOwner": {"login": "someone"}, "headRepository": {"name": "project"},
            "labels": {"nodes": [{"name": n} for n in labels]}}


class FullOpenList(unittest.TestCase):
    """Every job sees every open PR, not only the newest thousand.

    `gh pr list --limit 1000` lists newest first, so once a repository had more open PRs than that,
    every older PR was invisible to the jobs and never retired.
    """

    def test_the_listing_pages_through_graphql_filtered_by_label(self):
        with patch.object(hk, "REPO", "owner/name"), \
                patch.object(hk, "gh_jsonl", return_value=[node(7)]) as read:
            prs = hk.open_prs("awaiting-author")
        args = read.call_args.args[0]
        self.assertEqual(args[:3], ["api", "graphql", "--paginate"])
        for value in ("owner=owner", "name=name", "labels[]=awaiting-author"):
            # `-f`, not `-F`: a repository named `123` must stay a string.
            self.assertEqual(args[args.index(value) - 1], "-f")
        query = next(a for a in args if a.startswith("query="))
        # `gh --paginate` feeds pageInfo.endCursor back through the $endCursor variable; a query
        # that does not pass it to `after:` returns the first page on every request.
        self.assertIn("after: $endCursor", query)
        self.assertIn("labels: $labels", query)
        self.assertIn("pageInfo { hasNextPage endCursor }", query)
        self.assertNotIn("--limit", args)
        self.assertEqual([p["number"] for p in prs], [7])

    def test_without_a_label_the_listing_is_unfiltered(self):
        with patch.object(hk, "gh_jsonl", return_value=[node(7, labels=())]) as read:
            prs = hk.open_prs()
        args = read.call_args.args[0]
        self.assertFalse([a for a in args if a.startswith("labels")])
        self.assertNotIn("--limit", args)
        self.assertEqual([p["number"] for p in prs], [7])

    def test_nodes_carry_the_head_and_body_the_budget_and_marker_jobs_read(self):
        pr = hk.pr_from_graphql({**node(7), "headRefOid": "b" * 40, "body": None})
        self.assertEqual((pr["headRefOid"], pr["body"]), ("b" * 40, ""))

    def test_a_failed_page_aborts_rather_than_returning_a_partial_list(self):
        failed = unittest.mock.Mock(returncode=1, stdout='{"number": 1}\n', stderr="HTTP 502")
        with patch.object(hk.subprocess, "run", return_value=failed):
            with self.assertRaises(RuntimeError):
                hk.open_prs("ci-failed")

    def test_nodes_take_the_shape_the_jobs_read(self):
        pr = hk.pr_from_graphql(node(7, labels=("awaiting-author", "keep")))
        self.assertEqual(pr["labels"], [{"name": "awaiting-author"}, {"name": "keep"}])
        self.assertTrue(hk.has_keep_label(pr))
        self.assertIs(pr["isDraft"], False)
        self.assertFalse(pr["author"]["is_bot"])

    def test_a_bot_author_still_counts_as_an_automatic_bump(self):
        bump = node(9, typename="Bot")
        bump.update(headRefName="bump-mathlib/x", headRepositoryOwner={"login": "TauCetiProject"},
                    headRepository={"name": "TauCeti"})
        self.assertTrue(hk.core.automatic_bump(hk.pr_from_graphql(bump), repo="TauCetiProject/TauCeti"))

    def test_a_missing_author_does_not_crash_it(self):
        # A deleted account comes back as `author: null`.
        pr = hk.pr_from_graphql({**node(3), "author": None})
        self.assertFalse(pr["author"]["is_bot"])

    def test_old_prs_beyond_the_newest_thousand_are_retired(self):
        nodes = [node(n, updated="2099-01-01T00:00:00Z") for n in range(3000, 1000, -1)]
        nodes.append(node(5))  # the oldest PR, last in a newest-first listing
        def view(args):
            if args[:2] == ["pr", "view"]:
                return {"state": "OPEN", "isDraft": False, "updatedAt": "2020-01-01T00:00:00Z",
                        "labels": [{"name": "awaiting-author"}]}
            return []
        with patch.object(hk, "gh_json", side_effect=view), \
                patch.object(hk, "gh_jsonl", side_effect=lambda args: nodes if args[:2] == ["api", "graphql"] else []), \
                patch.object(hk, "latest_scoreboard_meta", return_value=None), \
                patch.object(hk, "close", return_value=True) as close:
            self.assertEqual(hk.main(), 0)
        self.assertEqual([c.args[0] for c in close.call_args_list], [5])

    def old_pr_below_two_thousand_newer_ones(self, **oldest):
        prs = [hk.pr_from_graphql(node(n, labels=())) for n in range(3000, 1000, -1)]
        prs.append(hk.pr_from_graphql(node(5, labels=())) | oldest)
        return prs

    def run_jobs(self, prs, *, view=None, meta=None):
        with patch.object(hk, "open_prs", side_effect=lambda label=None: labelled(prs, label)), \
                patch.object(hk, "gh_json", return_value=view or {}), \
                patch.object(hk, "latest_scoreboard_meta",
                             side_effect=lambda n: meta if n == 5 else None), \
                patch.object(hk, "close", return_value=True) as close:
            self.assertEqual(hk.main(), 0)
        return [c.args[0] for c in close.call_args_list]

    def test_an_empty_roadmap_pr_beyond_the_newest_thousand_is_closed(self):
        prs = self.old_pr_below_two_thousand_newer_ones(body='<!--tauceti-target:v1 {"id": "t"}-->')
        view = {"isDraft": False, "changedFiles": 0, "additions": 0, "deletions": 0, "labels": [],
                "updatedAt": "2020-01-01T00:00:00Z"}
        self.assertEqual(self.run_jobs(prs, view=view), [5])

    def test_a_spent_pr_beyond_the_newest_thousand_is_closed(self):
        prs = self.old_pr_below_two_thousand_newer_ones()
        meta = {"head_sha": "a" * 40, "full_rounds": hk.REVIEW_BUDGET, "states": {"correctness": "red"}}
        self.assertEqual(self.run_jobs(prs, meta=meta), [5])

    def test_a_duplicate_beyond_two_thousand_open_prs_is_closed(self):
        marker = '<!--tauceti-target:v1 {"id": "t"}-->'
        prs = self.old_pr_below_two_thousand_newer_ones(body=marker)
        prs[0] = prs[0] | {"body": marker}  # #3000, the newest
        view = {"isDraft": False, "changedFiles": 1, "additions": 1, "deletions": 0, "labels": [],
                "updatedAt": "2020-01-01T00:00:00Z"}
        self.assertEqual(self.run_jobs(prs, view=view), [3000])


class LabelSpell(unittest.TestCase):
    """`label_spell_start` decides how long a PR has been red, so it decides what gets closed."""

    def test_a_single_labelling_starts_the_spell(self):
        self.assertEqual(hk.label_spell_start([labeled(3)], "ci-failed"),
                         datetime.datetime(2026, 8, 3, tzinfo=UTC))

    def test_an_unlabelling_ends_it(self):
        # The build went green. Reading the stale `labeled` event as a live spell would close a PR
        # that is now fine, which is the worst thing this file could do.
        self.assertIsNone(hk.label_spell_start([labeled(3), unlabeled(5)], "ci-failed"))

    def test_relabelling_restarts_the_clock(self):
        # Every CI cycle unlabels and relabels, so a PR whose build is being re-run starts over.
        # This is what makes seven days mean abandonment rather than effort.
        self.assertEqual(
            hk.label_spell_start([labeled(3), unlabeled(5), labeled(9)], "ci-failed"),
            datetime.datetime(2026, 8, 9, tzinfo=UTC))

    def test_other_labels_are_ignored(self):
        events = [labeled(3, "merge-conflict"), labeled(4), unlabeled(6, "merge-conflict")]
        self.assertEqual(hk.label_spell_start(events, "ci-failed"),
                         datetime.datetime(2026, 8, 4, tzinfo=UTC))

    def test_a_pr_that_was_never_labelled_has_no_spell(self):
        self.assertIsNone(hk.label_spell_start([labeled(3, "awaiting-review")], "ci-failed"))

    def test_events_without_a_label_do_not_crash_it(self):
        # The timeline carries referenced/closed/assigned events too, with no label field.
        events = [{"event": "referenced", "created_at": at(2), "label": None}, labeled(4)]
        self.assertEqual(hk.label_spell_start(events, "ci-failed"),
                         datetime.datetime(2026, 8, 4, tzinfo=UTC))


class RedSelection(unittest.TestCase):
    """The list-side filter, which decides which PRs are even considered."""

    @staticmethod
    def pr(number, labels=("ci-failed",), draft=False):
        return {"number": number, "isDraft": draft,
                "labels": [{"name": n} for n in labels], "updatedAt": at(20)}

    def candidates(self, prs):
        return [p for p in prs
                if p.get("isDraft") is False and not hk.has_keep_label(p)
                and hk.has_label(p, hk.CI_FAILED_LABEL)]

    def test_a_red_pr_is_a_candidate(self):
        self.assertEqual([p["number"] for p in self.candidates([self.pr(1)])], [1])

    def test_a_keep_label_spares_it(self):
        for label in sorted(hk.KEEP_LABELS):
            with self.subTest(label=label):
                self.assertEqual(self.candidates([self.pr(1, ("ci-failed", label))]), [])

    def test_a_draft_is_spared(self):
        self.assertEqual(self.candidates([self.pr(1, draft=True)]), [])

    def test_an_unknown_draft_state_is_spared(self):
        # Fail closed, matching the stale job: isDraft must be explicitly False.
        p = self.pr(1)
        p["isDraft"] = None
        self.assertEqual(self.candidates([p]), [])

    def test_a_pr_that_is_not_red_is_not_a_candidate(self):
        self.assertEqual(self.candidates([self.pr(1, ("awaiting-review",))]), [])

    def test_the_default_window_is_a_week(self):
        self.assertEqual(hk.CI_FAILED_DAYS, 7)


class StaleSelection(unittest.TestCase):
    def run_case(self, *, labels=("awaiting-author",), draft=False, live_changes=None, updated="2020-01-01T00:00:00Z"):
        pr = {"number": 8282, "state": "OPEN", "isDraft": draft, "updatedAt": updated,
              "headRefOid": "a" * 40, "body": "", "labels": [{"name": x} for x in labels]}
        live = {**pr, **(live_changes or {})}
        def read(args):
            return live if args[:2] == ["pr", "view"] else [pr]
        with patch.object(hk, "gh_json", side_effect=read), \
             patch.object(hk, "open_prs", side_effect=lambda label=None: labelled([pr], label)), \
             patch.object(hk, "latest_scoreboard_meta", return_value=None) as scoreboard, \
             patch.object(hk, "close", return_value=True) as close:
            self.assertEqual(hk.main(), 0)
        return close, scoreboard

    def test_stale_author_status_does_not_require_an_associated_scoreboard(self):
        close, scoreboard = self.run_case()
        close.assert_called_once()
        # The unchanged budget pass still reads once; stale adds no history read.
        scoreboard.assert_called_once_with(8282)

    def test_no_author_status_never_closes_on_an_arbitrary_comment(self):
        close, _ = self.run_case(labels=())
        close.assert_not_called()

    def test_draft_and_operator_holds_remain_exempt(self):
        self.run_case(draft=True)[0].assert_not_called()
        for label in hk.KEEP_LABELS:
            with self.subTest(label=label):
                self.run_case(labels=("awaiting-author", label))[0].assert_not_called()

    def test_recent_activity_resets_the_existing_inactivity_clock(self):
        self.run_case(updated="2099-01-01T00:00:00Z")[0].assert_not_called()

    def test_live_push_hold_or_status_change_prevents_close(self):
        for changes in ({"updatedAt": "2099-01-01T00:00:00Z"}, {"state": "CLOSED"},
                        {"isDraft": True}, {"labels": [{"name": "awaiting-author"}, {"name": "keep"}]},
                        {"labels": [{"name": "awaiting-review"}]}):
            with self.subTest(changes=changes):
                self.run_case(live_changes=changes)[0].assert_not_called()


class AutomaticBump(unittest.TestCase):
    def test_no_retirement_path_closes_a_canonical_bot_bump(self):
        pr = {"number": 99, "isDraft": False, "headRefOid": "a" * 40,
              "updatedAt": "2020-01-01T00:00:00Z", "body": "",
              "author": {"is_bot": True}, "headRefName": "bump-mathlib/test",
              "headRepositoryOwner": {"login": "TauCetiProject"},
              "headRepository": {"name": "TauCeti"},
              "labels": [{"name": "ci-failed"}, {"name": hk.BUDGET_LABEL}]}
        with patch.object(hk.core, "REPO", "TauCetiProject/TauCeti"), \
                patch.object(hk, "gh_json", return_value=[pr]), \
                patch.object(hk, "open_prs", side_effect=lambda label=None: labelled([pr], label)), \
                patch.object(hk, "latest_scoreboard_meta", side_effect=AssertionError("bump must not be retired")), \
                patch.object(hk, "close", side_effect=AssertionError("bump must stay open")):
            self.assertEqual(hk.main(), 0)
        self.assertTrue(hk.core.automatic_bump(pr, repo="TauCetiProject/TauCeti"))
        self.assertFalse(hk.core.automatic_bump(pr, repo="another/repo"))
        for changes in [{"author": {"is_bot": False}},
                        {"headRepositoryOwner": {"login": "external"}},
                        {"headRefName": "feature"}]:
            self.assertFalse(hk.core.automatic_bump(pr | changes, repo="TauCetiProject/TauCeti"))


class Comment(unittest.TestCase):
    def test_it_says_why_and_how_to_opt_out(self):
        body = hk.CI_FAILED_COMMENT.format(days=hk.CI_FAILED_DAYS)
        self.assertIn("7", body)
        self.assertIn("branch is kept", body)
        self.assertIn("keep", body)


if __name__ == "__main__":
    unittest.main()
