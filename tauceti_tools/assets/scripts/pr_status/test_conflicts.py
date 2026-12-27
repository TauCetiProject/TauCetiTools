#!/usr/bin/env python3
"""Unit tests for the merge-conflict label sweep.

Every `gh` call is stubbed. The import fixture uses only local Git repositories.
Run with:  python3 test_conflicts.py
"""

import errno
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import conflicts  # noqa: E402
import stale_imports  # noqa: E402


def pr(number, conflicting, labels=None, base="main"):
    return {"number": number, "conflicting": conflicting, "base": base,
            "labels": labels or []}


class Reconcile(unittest.TestCase):
    """The label is the state, so reconcile is a two-way convergence."""

    def setUp(self):
        self.calls = []
        self._gh = conflicts._gh
        conflicts._gh = lambda args: self.calls.append(args) or ""
        self.addCleanup(setattr, conflicts, "_gh", self._gh)

    def kinds(self):
        """['comment'|'label'|'unlabel', ...] in the order they were issued."""
        out = []
        for args in self.calls:
            path = next((a for a in args if a.startswith("/repos/")), "")
            if "/comments" in path:
                out.append("comment")
            elif "DELETE" in args:
                out.append("unlabel")
            elif "/labels" in path:
                out.append("label")
        return out

    def test_a_new_conflict_is_commented_then_labelled(self):
        # Order matters: the label suppresses a repeat, so it must be written LAST
        # or a comment that fails is never retried.
        self.assertEqual(conflicts.reconcile(pr(7, True)), "labelled")
        self.assertEqual(self.kinds(), ["comment", "label"])

    def test_the_comment_names_the_prs_own_base(self):
        conflicts.reconcile(pr(7, True, base="release/v2"))
        body = [a for a in self.calls
                if any("/comments" in part for part in a)][0][-1]
        self.assertIn("release/v2", body)
        self.assertNotIn("`main`", body)

    def test_an_already_labelled_conflict_is_left_alone(self):
        self.assertEqual(conflicts.reconcile(pr(7, True, [conflicts.LABEL])), "unchanged")
        self.assertEqual(self.calls, [])

    def test_merging_again_removes_the_label(self):
        self.assertEqual(conflicts.reconcile(pr(7, False, [conflicts.LABEL])), "cleared")
        self.assertEqual(self.kinds(), ["unlabel"])

    def test_a_clean_unlabelled_pr_does_nothing(self):
        self.assertEqual(conflicts.reconcile(pr(7, False)), "unchanged")
        self.assertEqual(self.calls, [])

    def test_unknown_mergeability_changes_nothing_either_way(self):
        self.assertEqual(conflicts.reconcile(pr(7, None)), "skipped")
        self.assertEqual(conflicts.reconcile(pr(8, None, [conflicts.LABEL])), "skipped")
        self.assertEqual(self.calls, [])

    def test_a_parked_pr_is_left_entirely_alone(self):
        # Not labelled-but-silent: the label means "we told the author", so
        # labelling without commenting would leave the conflict permanently silent
        # once the hold came off, the label having already claimed it was handled.
        self.assertEqual(conflicts.reconcile(pr(7, True, ["keep"])), "parked")
        self.assertEqual(self.calls, [])

    def test_unparking_a_conflicting_pr_then_announces_it(self):
        self.assertEqual(conflicts.reconcile(pr(7, True, ["hold"])), "parked")
        self.assertEqual(conflicts.reconcile(pr(7, True)), "labelled")
        self.assertEqual(self.kinds(), ["comment", "label"])

    def test_a_merge_queue_member_is_not_told_to_rebase(self):
        # The queue lands the head it accepted and resolves conflicts with the base itself;
        # a push to a member does not land. When the queue hands the PR back it removes its
        # label, and the conflict is announced then.
        self.assertEqual(conflicts.reconcile(pr(7, True, ["bors-staging"])), "queued")
        self.assertEqual(self.calls, [])
        self.assertEqual(conflicts.reconcile(pr(7, True)), "labelled")
        self.assertEqual(self.kinds(), ["comment", "label"])

    def test_a_merge_queue_member_already_told_is_left_alone(self):
        self.assertEqual(conflicts.reconcile(pr(7, True, ["bors-staging", conflicts.LABEL])),
                         "unchanged")
        self.assertEqual(self.calls, [])

    def test_a_merge_queue_member_that_merges_again_loses_the_label(self):
        self.assertEqual(conflicts.reconcile(pr(7, False, ["bors-staging", conflicts.LABEL])),
                         "cleared")
        self.assertEqual(self.kinds(), ["unlabel"])

    def test_dry_run_decides_but_writes_nothing(self):
        self.assertEqual(conflicts.reconcile(pr(7, True), dry_run=True), "labelled")
        self.assertEqual(self.calls, [])


class ImportTrees(unittest.TestCase):
    """Local GitHub-style test merges over real Git objects, without network access."""

    def test_cleanup_retries_a_late_write_in_the_bare_repository(self):
        remove = os.rmdir
        calls = []

        def late_write(path, *args, **kwargs):
            if path != root:
                return remove(path, *args, **kwargs)
            calls.append(path)
            if len(calls) == 1:
                (Path(path) / "late").touch()
                raise OSError(errno.ENOTEMPTY, "Directory not empty")
            remove(path, *args, **kwargs)

        with patch.object(os, "rmdir", late_write):
            with stale_imports.temporary_repo() as root:
                self.assertTrue(Path(root).is_dir())
        self.assertEqual(calls, [root, root])
        self.assertFalse(Path(root).exists())

    @patch.object(stale_imports, "MAX_PACK_BYTES", 64 * 1024)
    def test_move_breaks_a_clean_merge_but_a_compatibility_module_restores_it(self):
        with tempfile.TemporaryDirectory() as root:
            env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "TEMP", "TMP") if k in os.environ}
            env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)

            def git(*args):
                return subprocess.run(
                    ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
                    cwd=root, env=env, capture_output=True, check=True, text=True,
                ).stdout.strip()

            def commit():
                git("add", "TauCeti")
                git("commit", "-m", "fixture")
                return git("rev-parse", "HEAD")

            git("init", "--template=", "--initial-branch", "main")
            git("config", "uploadpack.allowFilter", "true")
            git("config", "uploadpack.allowAnySHA1InWant", "true")
            project = Path(root) / "TauCeti"
            project.mkdir()
            old = project / "LieDerivative.lean"
            old.write_text("module\n")
            commit()
            git("switch", "-c", "pr")
            (project / "Uses.lean").write_text(
                "/- /- nested -/ import TauCeti.No -/\nmodule\nimport Mathlib\n"
                "public import TauCeti.LieDerivative -- old path\nimport TauCeti.Typo\n"
                "import TauCeti.Added\n")
            (project / "Added.lean").write_text("module\n")
            # On Linux this incompressible sibling exceeds the lowered pack
            # limit. The same PR's Uses.lean must still be checked.
            (project / "Big.lean").write_bytes(b"\0" + os.urandom(stale_imports.MAX_BYTES))
            head = commit()
            git("switch", "main")
            old.rename(project / "Basic.lean")
            base = commit()
            git("merge", "--no-ff", "pr", "-m", "test merge")
            git("update-ref", "refs/pull/7/merge", "HEAD")
            git("switch", "-c", "shim", base)
            old.write_text("import TauCeti.Basic\n")
            restored = commit()
            git("merge", "--no-ff", "pr", "-m", "merge after shim")
            git("update-ref", "refs/pull/8/merge", "HEAD")
            git("update-ref", "refs/pull/9/merge", "HEAD")
            rows = [dict(number=n, head_oid=head, base_oid=b) for n, b in
                    [(7, base), (8, restored), (9, base), (10, base)]]  # stale ref for 9, absent for 10
            self.assertEqual(stale_imports.scan(rows, Path(root).as_uri()),
                             {7: [("TauCeti/Uses.lean", "TauCeti.LieDerivative")]})

    def test_root_and_unicode_module_paths_are_examined(self):
        def git(command, *args):
            if command == "rev-list":
                return b"merge base head"
            self.assertIn("TauCeti.lean", args)
            return (":000000 100644 0 1 A\0TauCeti.lean\0"
                    ":000000 100644 0 2 A\0TauCeti/α.lean\0").encode()

        row = dict(number=7, head_oid="head", base_oid="base")
        self.assertEqual(stale_imports.changed_sources(git, row),
                         [("TauCeti.lean", "1"), ("TauCeti/α.lean", "2")])

    def test_large_header_keeps_late_imports(self):
        def git(command, flag, tree, separator, *paths):
            self.assertLessEqual(len(paths), 64)
            if tree == "head" and "TauCeti/Z.lean" in paths:
                return b"100644 blob abcd\tTauCeti/Z.lean\0"
            return b""

        row = dict(number=7, head_oid="head", base_oid="base")
        names = [f"TauCeti.File{i}" for i in range(512)] + ["TauCeti.Z"]
        self.assertEqual(stale_imports.find_gaps(git, row, [("TauCeti.lean", "oid")], {"oid": names}),
                         [("TauCeti.lean", "TauCeti.Z")])

    def test_header_stops_at_code_and_ignores_nested_comments_and_strings(self):
        text = ('/- outer\n/- inner -/\nimport TauCeti.Hidden\n-/\n'
                'module\npublic meta import TauCeti.Real\n'
                'def s := "import TauCeti.NotAHeader"\nimport TauCeti.Late')
        self.assertEqual(list(stale_imports.imports(text)), ["TauCeti.Real"])

    def test_multiline_header(self):
        text = "module\npublic /- hi -/\nimport\n TauCeti.Dep\nimport TauCeti.Old"
        self.assertEqual(list(stale_imports.imports(text)), ["TauCeti.Dep", "TauCeti.Old"])

    def test_adjacent_quotes_and_identifier_suffixes_do_not_hide_following_imports(self):
        source = ("module\npublic import«Init».Prelude\nimport all«Init».Prelude\n"
                  "import Foo.Bar!\nimport Foo.Bar?\nimport TauCeti.Old\n")
        self.assertEqual(list(stale_imports.imports(source)), ["TauCeti.Old"])

    def test_quoted_imports_are_skipped_without_ending_the_header(self):
        text = ("module\nimport «TauCeti».«Has.Dot»\nimport TauCeti.«Two Words»\n"
                "import «TauCeti.External»\npublic import TauCeti.Old\n"
                "import TauCeti.«unterminated\nimport TauCeti.Hidden\n")
        self.assertEqual(list(stale_imports.imports(text)), ["TauCeti.Old"])

    def test_failed_pack_does_not_skip_the_next_pack(self):
        def git(*args, data=None):
            if data == b"big\n":
                raise subprocess.CalledProcessError(1, ["git", "fetch"])
            if args[:2] == ("cat-file", "-s"):
                return b"20"
            return b"import TauCeti.Dep\n"

        with patch.object(stale_imports, "PACK_BLOBS", 1):
            self.assertEqual(stale_imports.fetch_headers(git, ("fetch",), ["big", "small"]),
                             {"small": ("TauCeti.Dep",)})

    def test_windows_rotate_and_wrap(self):
        rows = [pr(i, False) for i in range(5)]
        with patch.object(stale_imports, "WINDOW", 3):
            self.assertEqual(stale_imports.window(rows, 0), rows[:3])
            self.assertEqual(stale_imports.window(rows, 1), rows[3:])
            self.assertEqual(stale_imports.window(rows, 2), rows[1:3] + rows[:1])
        self.assertEqual(stale_imports.window(rows, 4)[0], rows[4])


class ImportScan(unittest.TestCase):
    def setUp(self):
        self.fetches = []
        self.bad = set()
        self.errors = {}
        self.rows = [dict(number=n, head_oid=f"head{n}", base_oid="base") for n in range(1, 5)]

    def git(self, *args, data=None):
        if args in self.errors:
            raise self.errors[args]
        if args[0] == "fetch":
            group = data.decode().splitlines()
            self.fetches.append(group)
            if self.bad.intersection(group):
                raise subprocess.CalledProcessError(1, ["git", "fetch"])
            return b""
        if args[:2] == ("cat-file", "-s"):
            return b"20"
        if args[:2] == ("cat-file", "blob"):
            return b"import TauCeti.Old\n"
        if args[0] == "ls-tree":
            return b"100644 blob x\tTauCeti/Old.lean\0" if args[2].startswith("head") else b""
        self.fail(args)

    def scan(self):
        def sources(git, row):
            return [("TauCeti/Uses.lean", row["head_oid"])]

        with patch.object(stale_imports, "changed_sources", sources):
            return stale_imports.scan_rows(self.git, ("fetch",), self.rows)

    def test_one_bad_blob_in_a_full_pack_does_not_hide_any_neighbor(self):
        blobs = [str(n) for n in range(stale_imports.PACK_BLOBS)]
        self.bad = {"65"}
        headers = stale_imports.fetch_headers(self.git, ("fetch",), blobs)
        self.assertEqual(set(headers), set(blobs) - self.bad)
        self.assertLessEqual(len(self.fetches), 1 + 2 * stale_imports.MAX_SPLITS)

    def test_failed_packs_share_one_retry_budget(self):
        self.bad = {row["head_oid"] for row in self.rows}
        with (patch.object(stale_imports, "MAX_SPLITS", 1), patch.object(stale_imports, "PACK_BLOBS", 2),
              patch.object(stale_imports, "MAX_FILES", 1)):
            self.assertEqual(self.scan(), {})
        self.assertEqual(self.fetches, [["head1", "head2"], ["head1"], ["head2"], ["head3", "head4"]])

    def test_bad_blob_and_failed_tree_only_skip_the_affected_rows(self):
        self.errors[("cat-file", "blob", "head2")] = subprocess.TimeoutExpired("git", 90)
        self.errors[("ls-tree", "-z", "refs/check/3", "--", "TauCeti/Old.lean")] = (
            subprocess.CalledProcessError(1, "git"))
        self.assertEqual(set(self.scan()), {1, 4})

    def test_deadline_in_final_tree_keeps_completed_findings(self):
        self.errors[("ls-tree", "-z", "head4", "--", "TauCeti/Old.lean")] = TimeoutError()
        self.assertEqual(set(self.scan()), {1, 2, 3})

    def test_deadline_in_next_pack_keeps_first_pack_findings(self):
        self.errors[("cat-file", "-s", "head3")] = TimeoutError()
        with patch.object(stale_imports, "PACK_BLOBS", 2), patch.object(stale_imports, "MAX_FILES", 1):
            self.assertEqual(set(self.scan()), {1, 2})


class ImportNotices(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, GITHUB_WORKFLOW_REF=(
            f"{stale_imports.REPO}/.github/workflows/merge-conflicts.yml@refs/heads/main"))
        env.start()
        self.addCleanup(env.stop)
        self.row = conflicts._row({"number": 7, "mergeable": "MERGEABLE", "baseRefName": "main",
                                   "headRefOid": "a" * 40, "baseRefOid": "b" * 40, "isDraft": False})
        self.posts = []
        self.previous = ""
        self.fresh = [self.row]

        def gh(args):
            if "POST" in args:
                self.posts.append(args)
                return ""
            return self.previous

        for stub in (patch.object(conflicts, "_gh", gh),
                     patch.object(conflicts, "prs_by_number", lambda numbers: self.fresh),
                     patch.object(stale_imports, "scan", return_value={7: [("TauCeti/P.lean", "TauCeti.Old")]})):
            stub.start()
            self.addCleanup(stub.stop)

    def test_local_sweep_does_not_post_as_the_operator(self):
        with patch.dict(os.environ, GITHUB_WORKFLOW_REF=""):
            conflicts.warn_stale_imports([self.row], dry_run=False)
        self.assertFalse(self.posts)

    def test_workflow_file_and_branch_are_case_sensitive(self):
        workflow = os.environ["GITHUB_WORKFLOW_REF"]
        for ref in (workflow.replace("merge-conflicts", "Merge-conflicts"),
                    workflow.removesuffix("/main") + "/Main"):
            with patch.dict(os.environ, GITHUB_WORKFLOW_REF=ref):
                conflicts.warn_stale_imports([self.row], dry_run=False)
        self.assertFalse(self.posts)

    def test_one_notice_per_head_with_no_label_write(self):
        conflicts.warn_stale_imports([self.row], dry_run=True)
        self.assertFalse(self.posts)
        conflicts.warn_stale_imports([self.row], dry_run=False)
        self.assertEqual(len(self.posts), 1)
        self.assertIn("/comments", self.posts[0][3])
        self.previous = self.posts[0][-1]
        self.assertIn("TauCeti.Old", self.previous)
        conflicts.warn_stale_imports([self.row], dry_run=False)
        self.assertEqual(len(self.posts), 1)
        self.row["head_oid"] = "c" * 40
        conflicts.warn_stale_imports([self.row], dry_run=False)
        self.assertEqual(len(self.posts), 2)

    def test_recheck_before_posting(self):
        for change in ({"head_oid": "c" * 40}, {"base_oid": "d" * 40}, {"base": "release"},
                       {"conflicting": True}, {"conflicting": None}, {"labels": ["Bors-Staging"]},
                       {"labels": ["hold"]}, {"labels": ["on-hold"]}, {"draft": True}):
            self.fresh = [dict(self.row, **change)]
            conflicts.warn_stale_imports([self.row], dry_run=False)
        self.fresh = []
        conflicts.warn_stale_imports([self.row], dry_run=False)
        self.assertFalse(self.posts)

    def test_no_scan_of_held_queued_or_conflicting_prs(self):
        rows = [dict(self.row, labels=[label]) for label in ("wip", "bors-staging")]
        rows += [dict(self.row, conflicting=value) for value in (True, None)]
        with patch.object(stale_imports, "scan", return_value={}) as scan:
            conflicts.warn_stale_imports(rows, dry_run=False)
        scan.assert_called_once_with([])


class Unknowns(unittest.TestCase):
    """UNKNOWN must cost the PR it affects, never the rest of the run."""

    def setUp(self):
        self._by_number, self._open = conflicts.prs_by_number, conflicts.open_prs
        self.addCleanup(setattr, conflicts, "prs_by_number", self._by_number)
        self.addCleanup(setattr, conflicts, "open_prs", self._open)
        conflicts.open_prs = lambda: self.fail("must not rescan every open PR")

    def test_a_later_round_fills_in_what_the_first_could_not(self):
        rows = [pr(1, None), pr(2, False)]
        conflicts.prs_by_number = lambda numbers: [pr(1, True), pr(2, False)]
        conflicts.resolve_unknowns(rows, sleep=lambda s: None)
        self.assertEqual([r["conflicting"] for r in rows], [True, False])

    def test_a_permanently_unknown_pr_stays_unknown(self):
        rows = [pr(1, None)]
        conflicts.prs_by_number = lambda numbers: [pr(1, None)]
        conflicts.resolve_unknowns(rows, sleep=lambda s: None)
        self.assertIsNone(rows[0]["conflicting"])

    def test_a_failed_re_read_keeps_what_is_already_known(self):
        def boom(numbers):
            raise RuntimeError("GitHub is down")
        rows = [pr(1, None), pr(2, True)]
        conflicts.prs_by_number = boom
        conflicts.resolve_unknowns(rows, sleep=lambda s: None)
        self.assertEqual([r["conflicting"] for r in rows], [None, True])

    def test_a_resolved_row_is_replaced_wholesale(self):
        # Pairing fresh mergeability with stale labels is how a PR gets commented
        # on twice.
        rows = [pr(1, None, labels=[])]
        conflicts.prs_by_number = lambda numbers: [pr(1, True, labels=[conflicts.LABEL])]
        conflicts.resolve_unknowns(rows, sleep=lambda s: None)
        self.assertEqual(rows[0]["labels"], [conflicts.LABEL])

    def test_no_unknowns_costs_no_extra_query(self):
        conflicts.prs_by_number = lambda numbers: self.fail("must not re-read when nothing is unknown")
        conflicts.resolve_unknowns([pr(1, False)], sleep=lambda s: None)

    def test_only_the_unknown_prs_are_re_read(self):
        asked = []
        def read(numbers):
            asked.append(set(numbers))
            return [pr(1, True)]
        conflicts.prs_by_number = read
        rows = [pr(1, None), pr(2, False), pr(3, None)]
        conflicts.resolve_unknowns(rows, sleep=lambda s: None)
        self.assertEqual(asked, [{1, 3}] + [{3}] * (conflicts.UNKNOWN_ROUNDS - 2))
        self.assertEqual([r["conflicting"] for r in rows], [True, False, None])

    def test_the_re_read_asks_for_each_number_and_skips_prs_no_longer_open(self):
        calls = []
        def gh(args):
            calls.append(args)
            query = next(a for a in args if a.startswith("query="))
            nodes = {f"pr{n}": {"number": n, "state": "OPEN", "mergeable": "CONFLICTING",
                                "baseRefName": "main", "labels": {"nodes": []}}
                     for n in range(1, 251) if f"pr{n}: pullRequest(number:{n})" in query}
            nodes.get("pr7", {}).update(state="MERGED")
            if "pr9" in nodes:
                nodes["pr9"] = None
            return conflicts.json.dumps({"data": {"repository": nodes}})
        self.addCleanup(setattr, conflicts, "_gh", conflicts._gh)
        conflicts._gh = gh
        rows = self._by_number(range(1, 251))
        self.assertEqual(len(calls), 3)
        self.assertEqual([r["number"] for r in rows], [n for n in range(1, 251) if n not in (7, 9)])
        self.assertEqual(rows[0], pr(1, True))


class EnsureLabel(unittest.TestCase):
    """The label is the episode state, so a missing one must stop the sweep."""

    def setUp(self):
        self._run = conflicts.subprocess.run
        self.addCleanup(setattr, conflicts.subprocess, "run", self._run)

    def results(self, *pairs):
        seq = [type("R", (), {"returncode": c, "stderr": e, "stdout": ""})()
               for c, e in pairs]
        conflicts.subprocess.run = lambda *a, **k: seq.pop(0)

    def test_an_existing_label_needs_no_create(self):
        self.results((0, ""))
        conflicts.ensure_label()

    def test_a_missing_label_is_created(self):
        self.results((1, "gh: Not Found (HTTP 404)"), (0, ""))
        conflicts.ensure_label()

    def test_a_concurrent_create_is_fine(self):
        self.results((1, "404"), (1, "already_exists"))
        conflicts.ensure_label()

    def test_an_unconfirmable_label_raises_rather_than_proceeding(self):
        # The finding: silently returning here let the sweep comment on every
        # conflicting PR while every label write failed, so the next run commented
        # on them all again.
        self.results((1, "gh: Bad gateway (HTTP 502)"), (1, "gh: Bad gateway (HTTP 502)"))
        with self.assertRaises(RuntimeError):
            conflicts.ensure_label()


class Sweep(unittest.TestCase):
    def setUp(self):
        self._open, self._reconcile = conflicts.open_prs, conflicts.reconcile
        self._ensure = conflicts.ensure_label
        self.seen = []
        conflicts.ensure_label = lambda: None
        conflicts.reconcile = lambda p, dry_run=False: self.seen.append(p["number"])
        self.addCleanup(setattr, conflicts, "prs_by_number", conflicts.prs_by_number)
        conflicts.prs_by_number = lambda numbers: [p for p in conflicts.open_prs() if p["number"] in numbers]
        self.addCleanup(setattr, conflicts, "open_prs", self._open)
        self.addCleanup(setattr, conflicts, "reconcile", self._reconcile)
        self.addCleanup(setattr, conflicts, "ensure_label", self._ensure)

    def test_an_unknown_pr_does_not_starve_the_others(self):
        # The whole reason this is not the upstream action: there, one permanently
        # unknown PR abandons the page and everything after it.
        conflicts.open_prs = lambda: [pr(1, None), pr(2, True), pr(3, True)]
        self.assertEqual(conflicts.sweep(sleep=lambda s: None), 0)
        self.assertEqual(self.seen, [2, 3])

    def test_one_failing_pr_does_not_stop_the_rest(self):
        def boom(p, dry_run=False):
            if p["number"] == 1:
                raise RuntimeError("GitHub said no")
            self.seen.append(p["number"])
        conflicts.open_prs = lambda: [pr(1, True), pr(2, True)]
        conflicts.reconcile = boom
        self.assertEqual(conflicts.sweep(sleep=lambda s: None), 1)
        self.assertEqual(self.seen, [2])

    def test_the_label_is_provisioned_only_when_something_needs_it(self):
        created = []
        conflicts.ensure_label = lambda: created.append(True)
        conflicts.open_prs = lambda: [pr(1, False), pr(2, False)]
        conflicts.sweep(sleep=lambda s: None)
        self.assertEqual(created, [])
        conflicts.open_prs = lambda: [pr(1, True)]
        conflicts.sweep(sleep=lambda s: None)
        self.assertEqual(created, [True])

    def test_dry_run_provisions_nothing(self):
        created = []
        conflicts.ensure_label = lambda: created.append(True)
        conflicts.open_prs = lambda: [pr(1, True)]
        conflicts.sweep(dry_run=True, sleep=lambda s: None)
        self.assertEqual(created, [])

    def test_import_scan_failure_leaves_label_reconciliation_intact(self):
        conflicts.open_prs = lambda: [pr(1, True), pr(2, False)]
        conflicts.ensure_label = lambda: None
        with patch.object(conflicts, "warn_stale_imports", side_effect=TimeoutError):
            self.assertEqual(conflicts.sweep(), 0)
        self.assertEqual(self.seen, [1, 2])


if __name__ == "__main__":
    unittest.main()
