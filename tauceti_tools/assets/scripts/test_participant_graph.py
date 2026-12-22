#!/usr/bin/env python3
"""Tests for the participation snapshot graph.

Run with:

    PYTHONPATH=scripts python3 scripts/test_participant_graph.py
"""

import json
import pathlib
import tempfile
import subprocess
import unittest
import xml.etree.ElementTree as ET
from unittest import mock

import participant_graph as pg


class ParticipantGraphTest(unittest.TestCase):
    def test_filters_bot_suffixes_and_app_aliases(self):
        self.assertIsNone(pg.canonical_human("github-actions[bot]"))
        self.assertIsNone(pg.canonical_human("tauceti-review-bot"))
        self.assertIsNone(pg.canonical_human("Copilot"))
        self.assertIsNone(pg.canonical_human("claude"))
        self.assertEqual(pg.canonical_human("CBirkbeck"), "cbirkbeck")

    def test_extracts_authors_and_participants(self):
        page = {
            "data": {"repository": {"pullRequests": {
                "nodes": [{
                    "number": 7,
                    "author": {"login": "HumanAuthor"},
                    "participants": {
                        "nodes": [
                            {"login": "HumanReviewer"},
                            {"login": "github-actions[bot]"},
                        ],
                        "pageInfo": {"hasNextPage": False},
                    },
                }],
                "pageInfo": {"hasNextPage": True, "endCursor": "next"},
            }}},
        }

        people, has_next, cursor = pg.actors_from_page(
            page, "pullRequests", "owner/repo"
        )

        self.assertEqual(people, {"humanauthor", "humanreviewer"})
        self.assertTrue(has_next)
        self.assertEqual(cursor, "next")

    def test_refuses_to_undercount_large_conversations(self):
        page = {
            "data": {"repository": {"issues": {
                "nodes": [{
                    "number": 9,
                    "author": {"login": "person"},
                    "participants": {
                        "nodes": [],
                        "pageInfo": {"hasNextPage": True},
                    },
                }],
                "pageInfo": {"hasNextPage": False, "endCursor": None},
            }}},
        }

        with self.assertRaisesRegex(RuntimeError, "more than 100 participants"):
            pg.actors_from_page(page, "issues", "owner/repo")

    def test_connection_paginates_with_raw_cursor(self):
        def page(login, has_next, cursor):
            return {
                "data": {"repository": {"issues": {
                    "nodes": [{
                        "number": 1,
                        "author": {"login": login},
                        "participants": {
                            "nodes": [],
                            "pageInfo": {"hasNextPage": False},
                        },
                    }],
                    "pageInfo": {
                        "hasNextPage": has_next,
                        "endCursor": cursor,
                    },
                }}},
            }

        with mock.patch.object(
            pg, "gh_json",
            side_effect=[page("First", True, "opaque-cursor"), page("Second", False, None)],
        ) as query:
            people = pg.fetch_connection("owner/repo", "issues")

        self.assertEqual(people, {"first", "second"})
        second_args = query.call_args_list[1].args
        self.assertIn("cursor=opaque-cursor", second_args)
        self.assertEqual(second_args[second_args.index("cursor=opaque-cursor") - 1], "-f")

    def test_failing_page_is_retried_smaller_from_the_same_cursor(self):
        page = {
            "data": {"repository": {"issues": {
                "nodes": [{
                    "number": 1,
                    "author": {"login": "Someone"},
                    "participants": {"nodes": [], "pageInfo": {"hasNextPage": False}},
                }],
                "pageInfo": {"hasNextPage": False, "endCursor": None},
            }}},
        }
        failure = subprocess.CalledProcessError(1, ["gh"])
        with mock.patch.object(pg, "gh_json", side_effect=[failure, failure, page]) as query:
            people = pg.fetch_connection("owner/repo", "issues")

        self.assertEqual(people, {"someone"})
        sizes = [call.args[call.args.index("-F") + 1] for call in query.call_args_list]
        self.assertEqual(sizes, ["first=100", "first=50", "first=25"])

    def test_smaller_retry_keeps_the_cursor_of_the_last_good_page(self):
        def page(login, has_next, cursor):
            return {
                "data": {"repository": {"issues": {
                    "nodes": [{
                        "number": 1,
                        "author": {"login": login},
                        "participants": {"nodes": [], "pageInfo": {"hasNextPage": False}},
                    }],
                    "pageInfo": {"hasNextPage": has_next, "endCursor": cursor},
                }}},
            }
        failure = subprocess.CalledProcessError(1, ["gh"])
        with mock.patch.object(
            pg, "gh_json",
            side_effect=[page("First", True, "after-first"), failure, page("Second", False, None)],
        ) as query:
            people = pg.fetch_connection("owner/repo", "issues")

        self.assertEqual(people, {"first", "second"})
        failed, retried = query.call_args_list[1].args, query.call_args_list[2].args
        self.assertIn("cursor=after-first", failed)
        self.assertIn("cursor=after-first", retried)
        self.assertIn("first=50", retried)

    def test_smallest_page_failure_still_fails(self):
        failure = subprocess.CalledProcessError(1, ["gh"])
        with mock.patch.object(pg, "gh_json", side_effect=failure) as query:
            with self.assertRaises(subprocess.CalledProcessError):
                pg.fetch_connection("owner/repo", "issues")
        self.assertEqual(query.call_count, len(pg.PAGE_SIZES))

    @staticmethod
    def conversations(logins, cursor=None, updated="2026-01-01T00:00:00Z"):
        return {"data": {"repository": {"issues": {
            "nodes": [{"number": i, "updatedAt": updated, "author": {"login": login},
                       "participants": {"nodes": [], "pageInfo": {"hasNextPage": False}}}
                      for i, login in enumerate(logins)],
            "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor}}}}}

    def test_a_stopped_scan_goes_on_then_reads_only_updates(self):
        state, saved = {}, []
        with mock.patch.object(pg, "gh_json", side_effect=[
                self.conversations(["First"], "page-1"), KeyboardInterrupt]):
            with self.assertRaises(KeyboardInterrupt):
                pg.fetch_connection("owner/repo", "issues", state,
                                    lambda: saved.append(json.loads(json.dumps(state))))
        state = saved[-1]
        self.assertEqual((state["people"], state["cursor"]), (["first"], "page-1"))
        started = state["started"]

        with mock.patch.object(pg, "gh_json", side_effect=[self.conversations(["Second"])]) as query:
            people = pg.fetch_connection("owner/repo", "issues", state)
        self.assertIn("cursor=page-1", query.call_args.args)
        self.assertEqual(people, {"first", "second"})
        # Updates are due from when the scan began, not from when it ended.
        self.assertEqual(state, {"people": ["first", "second"], "since": started})

        later = "2999-01-01T00:00:00Z"
        with mock.patch.object(pg, "gh_json", side_effect=[
                self.conversations(["Third"], "page-1", later),
                self.conversations(["First"], "page-2")]) as query:
            people = pg.fetch_connection("owner/repo", "issues", state)
        self.assertEqual(query.call_count, 2)  # the third page is all older
        self.assertIn("UPDATED_AT, direction: DESC", " ".join(query.call_args.args))
        self.assertEqual(people, {"first", "second", "third"})
        self.assertGreater(state["since"], started)

    def test_pages_grow_back_after_a_heavy_one(self):
        failure = subprocess.CalledProcessError(1, ["gh"])
        good = [self.conversations(["A"], f"page-{i}") for i in range(pg.GOOD_PAGES_TO_GROW)]
        with mock.patch.object(pg, "gh_json", side_effect=[failure, *good, self.conversations(["B"])]) as query:
            pg.fetch_connection("owner/repo", "issues")
        sizes = [call.args[call.args.index("-F") + 1] for call in query.call_args_list]
        self.assertEqual((sizes[0], sizes[1], sizes[-2], sizes[-1]), ("first=100", "first=50", "first=50", "first=100"))

    def test_state_survives_between_runs_and_a_corrupt_one_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(pathlib.Path(tmp) / "state.json")
            with (mock.patch.object(pg, "REPOSITORIES", [("owner/repo", "repo", "#fff")]),
                  mock.patch.object(pg, "fetch_contributors", return_value={"committer"}),
                  mock.patch.object(pg, "fetch_connection", side_effect=lambda repo, field, state, save: (
                      state.update(people=["kept"]), save(), {"kept"})[-1])):
                self.assertEqual(pg.fetch_all(path), {"owner/repo": {"kept", "committer"}})
            self.assertEqual(pg.load_state(path)["owner/repo"]["issues"], {"people": ["kept"]})
            pathlib.Path(path).write_text("{")
            self.assertEqual(pg.load_state(path), {})

    def test_contributors_keep_linked_humans_only(self):
        payload = [[
            {"login": "Human", "type": "User"},
            {"login": "github-actions[bot]", "type": "Bot"},
            {"name": "Unlinked Human", "email": "human@example.com", "type": "Anonymous"},
        ]]
        with mock.patch.object(pg, "gh_json", return_value=payload):
            people = pg.fetch_contributors("owner/repo")

        self.assertEqual(people, {"human"})

    def test_loads_filters_and_renders_snapshot(self):
        repositories = {
            repo: ["SharedHuman", f"{label}Human", "Copilot"]
            for repo, label, _ in pg.REPOSITORIES
        }
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            data = tmp_path / "people.json"
            out = tmp_path / "people.svg"
            data.write_text(json.dumps({
                "generatedAt": "2026-07-29",
                "repositories": repositories,
            }))

            people, generated = pg.load_data(str(data))
            total = pg.render(people, "Participation", str(out), generated)
            svg = out.read_text()
            ET.fromstring(svg)

        self.assertEqual(total, 5)
        self.assertIn('class="total" x="50" y="91">5</text>', svg)
        self.assertIn("TauCetiRoadmap", svg)
        self.assertIn("2026-07-29", svg)
        self.assertIn("Multi-repo participants appear in each bar", svg)
        self.assertIn("<desc ", svg)

    def test_dump_and_load_round_trip(self):
        people = {
            repo: {"shared", label.casefold()}
            for repo, label, _ in pg.REPOSITORIES
        }
        with tempfile.TemporaryDirectory() as tmp:
            data = pathlib.Path(tmp) / "people.json"
            pg.dump_data(str(data), people, "2026-07-29")
            loaded, generated = pg.load_data(str(data))

        self.assertEqual(loaded, people)
        self.assertEqual(generated, "2026-07-29")


if __name__ == "__main__":
    unittest.main()
