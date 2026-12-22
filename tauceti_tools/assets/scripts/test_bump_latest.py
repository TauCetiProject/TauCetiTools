#!/usr/bin/env python3
"""Selection, fixed targets, and publication recovery without network or credentials."""

import base64
import copy
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import bump_latest as bl

OLD, NEW, TIP = (c * 40 for c in "abc")
# Newest first, as `git rev-list --first-parent` prints them: TIP, TAG2, MID, TAG1, NEXT, then OLD.
NEXT, TAG1, MID, TAG2 = (c * 40 for c in "d123")


def run(target, **kwargs):
    return (
        dict(
            head_sha=target,
            id=42,
            html_url="https://example.org/build/42",
            event="push",
            head_branch="master",
            status="completed",
            conclusion="success",
            head_repository={"full_name": bl.MATHLIB},
        )
        | kwargs
    )


def pr(target=NEW, **kwargs):
    return (
        dict(
            number=1,
            user={"type": "Bot"},
            head={"sha": target, "ref": "bump-mathlib/fix-test", "repo": {"full_name": bl.REPO}},
            base={"ref": "main"},
            labels=[],
        )
        | kwargs
    )


def content(target):
    return {
        "content": base64.b64encode(
            json.dumps({"packages": [{"name": "mathlib", "rev": target}]}).encode()
        ).decode()
    }


OLD_HEAD, NEW_HEAD = (c * 40 for c in "ef")
MAIN, MERGED = (c * 40 for c in "45")


def statuses(*rows, total=None):
    """A combined commit status response with `(context, state[, description])` rows."""
    found = [dict(context=r[0], state=r[1], description=(r[2] if len(r) > 2 else "")) for r in rows]
    return {"statuses": found, "total_count": len(found) if total is None else total}


GREEN_ROWS = (("build", "success"), ("bump-guard", "success"), ("scope", "success"))
GREEN = statuses(*GREEN_ROWS)
BODY = f"Bump\n\n{bl.BUMP_BODY_MARK} and may checkpoint partial source repairs.\n"


def checks(*rows):
    """A check-runs response with `(name, status)` rows."""
    return {"check_runs": [dict(name=n, status=st) for n, st in rows], "total_count": len(rows)}


IDLE = checks(("pr-build / sandboxed-build", "completed"), ("reconcile", "in_progress"))


class FakeGitHub:
    """Routes the GitHub reads a retarget makes. The old bump #7 targets NEW."""

    def __init__(self, age_hours=bl.BUMP_RETARGET_HOURS + 1, labels=(), existing=(), carried="ahead",
                 statuses=GREEN, title=f"chore: bump Mathlib to {NEW[:8]}", check_runs=IDLE):
        self.old = pr(
            number=7,
            state="open",
            title=title,
            body=BODY,
            head={"sha": OLD_HEAD, "ref": f"bump-mathlib/{NEW}", "repo": {"full_name": bl.REPO}},
            labels=[{"name": name} for name in labels],
        )
        self.new = pr(
            number=8,
            state="open",
            title=f"chore: bump Mathlib to {TIP[:8]}",
            head={"sha": NEW_HEAD, "ref": f"bump-mathlib/{TIP}", "repo": {"full_name": bl.REPO}},
            body="Bump\n\n<!-- tauceti-retarget-from: #7 -->\n",
        )
        self.age_hours = age_hours
        self.existing = list(existing)
        self.carried = carried
        self.statuses = statuses
        self.check_runs = check_runs
        self.calls = []

    def api(self, path):
        self.calls.append(path)
        if path == f"repos/{bl.REPO}/pulls/7":
            return self.old
        if path == f"repos/{bl.REPO}/pulls/8":
            return self.new
        if path.startswith(f"repos/{bl.REPO}/commits/{OLD_HEAD}/status"):
            if isinstance(self.statuses, Exception):
                raise self.statuses
            return self.statuses
        if path.startswith(f"repos/{bl.REPO}/commits/{OLD_HEAD}/check-runs"):
            if isinstance(self.check_runs, Exception):
                raise self.check_runs
            return self.check_runs
        if path.startswith(f"repos/{bl.MATHLIB}/actions/workflows/build.yml/runs?head_sha="):
            return {"workflow_runs": [run(path.split("head_sha=")[1].split("&")[0])]}
        if path.startswith(f"repos/{bl.REPO}/contents/lake-manifest.json?ref="):
            ref = path.split("ref=")[1]
            return content(NEW if ref == OLD_HEAD else TIP)
        if path.startswith(f"repos/{bl.MATHLIB}/git/commits/"):
            stamp = bl.time.time() - self.age_hours * 3600
            return {"committer": {"date": datetime.fromtimestamp(stamp, timezone.utc).isoformat()}}
        if path.startswith(f"repos/{bl.MATHLIB}/actions/runs/"):
            return run(TIP)
        if path.startswith(f"repos/{bl.REPO}/pulls?state=all&head="):
            return self.existing
        if path.startswith(f"repos/{bl.REPO}/pulls?state=open&head="):
            return [self.new]
        if path.startswith(f"repos/{bl.REPO}/compare/"):
            return {"status": self.carried}
        raise AssertionError(f"unexpected read {path}")


class BumpTests(unittest.TestCase):
    def test_history_order_beats_completion_order_and_deduplicates(self):
        self.assertEqual(
            bl.ordered_runs([run(NEW), run(TIP), run(TIP)], [TIP, NEW]), [run(TIP), run(NEW)]
        )
        for changes in [
            dict(event="workflow_dispatch"),
            dict(head_branch="staging"),
            dict(status="in_progress"),
            dict(conclusion="failure"),
            dict(head_repository={"full_name": "attacker/mathlib"}),
        ]:
            self.assertEqual(bl.ordered_runs([run(TIP, **changes)], [TIP]), [])

    def test_manifest_derivation_matches_the_existing_guard(self):
        fixtures = Path(__file__).with_name("bump_manifest_fixtures")
        base, upstream = (
            json.loads((fixtures / name).read_text()) for name in ["base.json", "mathlib.json"]
        )
        before = copy.deepcopy(base)
        proposed = bl.derive_manifest(base, upstream, NEW)
        self.assertEqual(base, before)
        self.assertEqual(bl.pin(proposed), NEW)
        self.assertEqual(bl.problems(proposed, upstream, base), [])
        self.assertTrue(all(p["inherited"] for p in proposed["packages"] if p["name"] != "mathlib"))

    def test_fixed_target_holds_and_obsolete_closure(self):
        data = {
            "content": base64.b64encode(
                json.dumps({"packages": [{"name": "mathlib", "rev": NEW}]}).encode()
            ).decode()
        }
        with (
            patch.object(bl, "api", return_value=data),
            patch.object(bl, "relationship", return_value="ahead"),
        ):
            self.assertEqual(bl.bump_state(OLD, [pr()]), ([pr()], []))
        with (
            patch.object(bl, "api", return_value=data),
            patch.object(bl, "relationship", return_value="behind"),
        ):
            self.assertEqual(bl.bump_state(TIP, [pr()]), ([], [pr()]))
        held = pr(labels=[{"name": "hold"}])
        with patch.object(bl, "api", side_effect=AssertionError("held target must not be changed")):
            self.assertEqual(bl.bump_state(TIP, [held]), ([held], []))

    def test_divergence_does_not_authorize_obsolete_closure(self):
        with patch.object(bl, "api", return_value={"status": "diverged"}):
            with self.assertRaises(RuntimeError):
                bl.relationship(OLD, NEW)

    def test_partial_cache_only_is_a_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            checkout = Path(tmp) / "mathlib"
            checkout.mkdir()
            (checkout / "lean-toolchain").write_text("leanprover/lean4:v4.35.0\n")
            for warning in (
                "Warning: some files were not found in the cache.",
                "Warning: 17 file(s) were not found in the cache.",
            ):
                with (
                    self.subTest(warning=warning),
                    patch.object(bl, "command", side_effect=["", "", warning]) as cmd,
                ):
                    self.assertFalse(bl.verify_cache(checkout, NEW))
                    self.assertTrue(cmd.call_args.kwargs["combined"])
                    environment = cmd.call_args.kwargs["env"]
                    self.assertNotIn("GH_TOKEN", environment)
                    self.assertNotIn("GITHUB_TOKEN", environment)
            with patch.object(bl, "command", side_effect=RuntimeError("network down")):
                with self.assertRaisesRegex(RuntimeError, "network down"):
                    bl.verify_cache(checkout, NEW)
            with patch.object(bl, "command", side_effect=["", "", "downloaded", ""]) as cmd:
                self.assertTrue(bl.verify_cache(checkout, NEW))
                self.assertIn("--rehash", cmd.call_args.args[0])

    def test_release_tags_peel_annotated_tags_and_ignore_other_names(self):
        listing = "\n".join(
            [
                f"{TAG1}\trefs/tags/v4.36.0-rc1",
                f"{MID}\trefs/tags/v4.36.0-rc2",
                f"{TAG2}\trefs/tags/v4.36.0-rc2^{{}}",
                f"{TIP}\trefs/tags/v4.36.0-nightly",
                f"{NEXT}\trefs/tags/vfoo",
            ]
        )
        with patch.object(bl, "command", return_value=listing) as cmd:
            self.assertEqual(bl.release_tags(), {TAG1: ["v4.36.0-rc1"], TAG2: ["v4.36.0-rc2"]})
            self.assertEqual(cmd.call_args.args[0][:3], ["git", "ls-remote", "--tags"])

    NEWER = [TIP, TAG2, MID, TAG1, NEXT]
    TAGS = {TAG1: ["v4.36.0-rc1"], TAG2: ["v4.36.0-rc2"]}

    def runs(self):
        return [run(c) for c in self.NEWER]

    def test_the_oldest_release_tag_beats_a_newer_cached_commit(self):
        probed = []
        chosen = bl.choose(
            self.runs(), self.NEWER, self.TAGS, lambda c: probed.append(c) or True, lambda c: 0
        )
        self.assertEqual(chosen, run(TAG1))
        self.assertEqual(probed, [TAG1])

    def test_an_unselectable_young_release_waits_rather_than_bumping_around_it(self):
        for runs, verify in [
            ([run(c) for c in self.NEWER if c != TAG1], lambda c: True),  # build unfinished
            (self.runs(), lambda c: c != TAG1),  # cache incomplete
        ]:
            with self.subTest():
                self.assertIsNone(bl.choose(runs, self.NEWER, self.TAGS, verify, lambda c: 3600))

    def test_an_unselectable_old_release_is_stepped_over_to_the_next_one(self):
        chosen = bl.choose(
            self.runs(), self.NEWER, self.TAGS, lambda c: c != TAG1,
            lambda c: bl.RELEASE_GRACE_SECONDS,
        )
        self.assertEqual(chosen, run(TAG2))

    def test_after_every_release_is_stepped_over_the_newest_cache_wins(self):
        chosen = bl.choose(
            self.runs(), self.NEWER, self.TAGS, lambda c: c not in self.TAGS,
            lambda c: bl.RELEASE_GRACE_SECONDS,
        )
        self.assertEqual(chosen, run(TIP))

    def test_without_a_release_in_range_the_newest_cache_wins(self):
        self.assertEqual(bl.choose(self.runs(), self.NEWER, {}, lambda c: True, lambda c: 0), run(TIP))
        self.assertEqual(
            bl.choose(self.runs(), self.NEWER, {OLD: ["v4.35.0"]}, lambda c: True, lambda c: 0), run(TIP)
        )

    def selector_commands(self, tags="", entries=(), toolchains=None):
        def cmd(args, **kwargs):
            if "rev-list" in args:
                return "\n".join([*self.NEWER, OLD])
            if "ls-remote" in args:
                return tags
            if args[:2] == ["git", "log"]:
                return "\n".join(entries)
            if args[:2] == ["git", "show"] and args[2].endswith(":lean-toolchain"):
                return (toolchains or {})[args[2].split(":")[0]]
            if args[:2] == ["git", "show"]:
                raise AssertionError("a selectable release needs no age check")
            return ""

        return cmd

    def test_selector_stops_at_a_toolchain_entry_before_its_tag_exists(self):
        toolchains = {NEXT: "leanprover/lean4:nightly-2026-11-01\n",
                      TAG1: "leanprover/lean4:v4.36.0-rc1\n",
                      TAG2: "leanprover/lean4:v4.36.0-rc1\n"}
        listing = self.runs()[:1]  # a busy master: the listing misses older successes
        direct = {c: [run(c)] for c in self.NEWER}

        def api(path):
            if "head_sha=" in path:
                return {"workflow_runs": direct[path.split("head_sha=")[1].split("&")[0]]}
            return {"workflow_runs": listing}

        with (
            patch.object(bl, "command", side_effect=self.selector_commands(
                entries=[NEXT, TAG1, TAG2], toolchains=toolchains)),
            patch.object(bl, "api", side_effect=api),
            patch.object(bl, "verify_cache", return_value=True) as probe,
            patch.object(bl, "declined", return_value=False),
        ):
            self.assertEqual(bl.select_target(OLD), run(TAG1))
            self.assertEqual([c.args[1] for c in probe.call_args_list], [TAG1])

    def test_selector_stops_at_a_release_tag_on_master(self):
        with (
            patch.object(bl, "command", side_effect=self.selector_commands(
                tags=f"{TAG1}\trefs/tags/v4.36.0-rc1")),
            patch.object(bl, "api", return_value={"workflow_runs": self.runs()}),
            patch.object(bl, "verify_cache", return_value=True) as probe,
            patch.object(bl, "declined", return_value=False),
        ):
            self.assertEqual(bl.select_target(OLD), run(TAG1))
            self.assertEqual([c.args[1] for c in probe.call_args_list], [TAG1])

    def test_a_release_whose_bump_was_closed_unmerged_is_stepped_over(self):
        chosen = bl.choose(
            self.runs(), self.NEWER, self.TAGS, lambda c: True, lambda c: 0,
            refused=lambda c: c == TAG1,
        )
        self.assertEqual(chosen, run(TAG2))

    def test_only_an_unmerged_closure_declines_a_release(self):
        for prs, expected in [([], False), ([{"merged_at": "2026-11-01T00:00:00Z"}], False),
                              ([{"merged_at": None}], True)]:
            with self.subTest(prs=prs), patch.object(bl, "api", side_effect=[prs, {"items": []}]) as api:
                self.assertEqual(bl.declined(TAG1), expected)
                self.assertIn(f"head=TauCetiProject:bump-mathlib/{TAG1}", api.call_args_list[0].args[0])

    def test_a_bump_retargeted_onto_a_release_and_closed_declines_it(self):
        # Retargeted in place, the PR keeps its first target's branch name; its title names TAG1.
        for title, expected in [
            (f"chore: bump Mathlib to v4.36.0-rc1 ({TAG1[:8]})", True),
            (f"chore: bump Mathlib to {TAG1[:8]}", True),
            (f"chore: bump Mathlib to {NEW[:8]}", False),
            (f"fix: something about {TAG1[:8]}", False),
        ]:
            with self.subTest(title=title), patch.object(
                bl, "api", side_effect=[[], {"items": [{"title": title}]}]
            ) as api:
                self.assertEqual(bl.declined(TAG1), expected)
                query = api.call_args_list[1].args[0]
                self.assertIn("is:unmerged", query)
                self.assertIn(f"{TAG1[:8]}+in:title", query)
                self.assertIn("author:app/tauceti-review-bot+", query)

    def test_toolchain_entries_keep_the_first_commit_per_release(self):
        toolchains = {NEXT: "leanprover/lean4:nightly-2026-11-01", TAG1: "leanprover/lean4:v4.36.0-rc1",
                      MID: "leanprover/lean4:v4.36.0-rc1", TAG2: "leanprover/lean4:v4.36.0-rc2"}
        with patch.object(bl, "command", side_effect=self.selector_commands(
                entries=[NEXT, TAG1, MID, TAG2], toolchains=toolchains)):
            self.assertEqual(bl.toolchain_entries("checkout", OLD),
                             {TAG1: ["v4.36.0-rc1"], TAG2: ["v4.36.0-rc2"]})

    def test_release_tags_are_read_outside_the_credentialed_checkout(self):
        with patch.object(bl, "command", return_value="") as cmd:
            bl.release_tags()
        self.assertEqual(cmd.call_args.kwargs["cwd"], bl.tempfile.gettempdir())

    def test_selector_skips_missing_cache_but_not_transport_failures(self):
        def cmd(args, **kwargs):
            return "\n".join([TIP, NEW, OLD]) if "rev-list" in args else ""

        with (
            patch.object(bl, "command", side_effect=cmd),
            patch.object(bl, "api", return_value={"workflow_runs": [run(NEW), run(TIP)]}),
        ):
            with patch.object(bl, "verify_cache", side_effect=[False, True]) as probe:
                self.assertEqual(bl.select_target(OLD), run(NEW))
                self.assertEqual([c.args[1] for c in probe.call_args_list], [TIP, NEW])
            with patch.object(bl, "verify_cache", side_effect=RuntimeError("API failure")) as probe:
                with self.assertRaises(RuntimeError):
                    bl.select_target(OLD)
                self.assertEqual(probe.call_count, 1)

    def test_publication_preserves_active_repairs(self):
        github = FakeGitHub(age_hours=bl.BUMP_RETARGET_HOURS - 1)
        with (
            patch.object(bl, "command", return_value=OLD) as cmd,
            patch.object(
                bl.Path,
                "read_text",
                return_value=json.dumps({"packages": [{"name": "mathlib", "rev": OLD}]}),
            ),
            patch.object(bl, "open_bumps", return_value=[github.old]),
            patch.object(bl, "bump_state", return_value=([github.old], [])),
            patch.object(bl, "api", side_effect=github.api),
            patch.object(bl, "queue_waiting", side_effect=AssertionError("fresh bump needs no queue")),
        ):
            bl.publish(TIP, 42)
            self.assertEqual(cmd.call_count, 1)
            self.assertFalse(any("runs/" in path for path in github.calls))

    def test_closed_pr_is_not_reopened(self):
        with (
            patch.object(bl, "command", return_value=OLD),
            patch.object(
                bl.Path,
                "read_text",
                return_value=json.dumps({"packages": [{"name": "mathlib", "rev": OLD}]}),
            ),
            patch.object(bl, "open_bumps", return_value=[]),
            patch.object(bl, "bump_state", return_value=([], [])),
            patch.object(bl, "relationship", return_value="ahead"),
            patch.object(bl, "api", side_effect=[run(NEW), [{"number": 9, "state": "closed"}]]),
        ):
            bl.publish(NEW, 42)

    def test_new_hold_prevents_obsolete_closure(self):
        held = pr(state="open", labels=[{"name": "hold"}])
        with (
            patch.object(bl, "command", return_value=OLD) as commands,
            patch.object(
                bl.Path,
                "read_text",
                return_value=json.dumps({"packages": [{"name": "mathlib", "rev": TIP}]}),
            ),
            patch.object(bl, "open_bumps", return_value=[pr()]),
            patch.object(bl, "bump_state", side_effect=[([], [pr()]), ([held], [])]),
            patch.object(bl, "api", return_value=held),
        ):
            bl.publish(NEW, 42)
            self.assertFalse(
                any(c.args[0][:3] == ["gh", "pr", "close"] for c in commands.call_args_list)
            )

    def test_existing_repair_branch_is_never_overwritten(self):
        fixtures = Path(__file__).with_name("bump_manifest_fixtures")
        base, upstream = (
            json.loads((fixtures / name).read_text()) for name in ["base.json", "mathlib.json"]
        )
        existing = {
            "content": base64.b64encode(
                json.dumps({"packages": [{"name": "mathlib", "rev": NEW}]}).encode()
            ).decode()
        }

        def cmd(args, **kwargs):
            return (
                OLD
                if args[:3] == ["git", "rev-parse", "HEAD"]
                else (NEW + "\tbranch" if "ls-remote" in args else "")
            )

        with (
            patch.object(bl, "command", side_effect=cmd) as commands,
            patch.object(bl.Path, "read_text", return_value=json.dumps(base)),
            patch.object(bl, "open_bumps", return_value=[]),
            patch.object(bl, "bump_state", return_value=([], [])),
            patch.object(bl, "relationship", return_value="ahead"),
            patch.object(bl, "api", side_effect=[run(NEW), [], existing]),
            patch.object(
                bl,
                "upstream_file",
                side_effect=[json.dumps(upstream), "leanprover/lean4:v4.35.0\n"],
            ),
            patch.object(bl.Path, "write_text"),
            patch.object(bl, "release_tags", return_value={NEW: ["v4.36.0-rc2"]}),
        ):
            bl.publish(NEW, 42)
            self.assertFalse(any("push" in c.args[0] for c in commands.call_args_list))
            created = [c.args[0] for c in commands.call_args_list if c.args[0][:3] == ["gh", "pr", "create"]]
            self.assertEqual(len(created), 1)
            title = created[0][created[0].index("--title") + 1]
            self.assertEqual(title, f"chore: bump Mathlib to v4.36.0-rc2 ({NEW[:8]})")


class RetargetTests(unittest.TestCase):
    def publish(self, github, *, waiting=(), queue_error=None, target=TIP, merge_error=None, queue=None):
        """Publish `target` with the active bump #7 open; return the commands."""
        fixtures = Path(__file__).with_name("bump_manifest_fixtures")
        base, upstream = (
            json.loads((fixtures / name).read_text()) for name in ["base.json", "mathlib.json"]
        )

        def cmd(args, **kwargs):
            if args[:2] == ["git", "merge"] and args[2] != "--abort" and merge_error:
                raise RuntimeError(merge_error)
            if args[:3] == ["git", "rev-parse", "HEAD"]:
                return MAIN if "cwd" not in kwargs else MERGED
            if args[:3] == ["git", "rev-parse", "FETCH_HEAD"]:
                return OLD_HEAD
            return ""

        relationships = {(OLD, NEW): "ahead", (OLD, TIP): "ahead", (NEW, TIP): "ahead"}
        with (
            patch.object(bl, "command", side_effect=cmd) as commands,
            patch.object(bl.Path, "read_text", return_value=json.dumps(base)),
            patch.object(bl.Path, "write_text", autospec=True) as self.writes,
            patch.object(bl, "open_bumps", return_value=[github.old]),
            patch.object(bl, "bump_state", return_value=([github.old], [])),
            patch.object(bl, "relationship", side_effect=lambda a, b: relationships.get((a, b), "behind")),
            patch.object(bl, "api", side_effect=github.api),
            patch.object(
                bl, "upstream_file", side_effect=[json.dumps(upstream), "leanprover/lean4:v4.35.0\n"]
            ),
            patch.object(bl, "release_tags", return_value={}),
            patch.object(
                bl, "queue_waiting", side_effect=queue or queue_error, return_value=set(waiting)
            ),
        ):
            bl.publish(target, 42)
        self.commands = [c.args[0] for c in commands.call_args_list]
        self.kwargs = [c.kwargs for c in commands.call_args_list]
        return self.commands

    def bodies(self):
        return [c.args[1] for c in self.writes.call_args_list if c.args[0].name == "body.md"]

    @staticmethod
    def pushed(commands):
        return [c for c in commands if c[:2] == ["git", "push"]]

    @staticmethod
    def closed(commands):
        return [c for c in commands if c[:3] == ["gh", "pr", "close"]]

    @staticmethod
    def edited(commands):
        return [c for c in commands if c[:3] == ["gh", "pr", "edit"]]

    @staticmethod
    def created(commands):
        return [c for c in commands if c[:3] == ["gh", "pr", "create"]]

    def assert_untouched(self, commands, github):
        self.assertEqual(self.pushed(commands), [])
        self.assertEqual(self.closed(commands), [])
        self.assertEqual(self.edited(commands), [])
        self.assertEqual(self.created(commands), [])
        self.assertFalse(any(c[:2] == ["git", "merge"] for c in commands))
        self.assertFalse(any("actions/runs/" in path for path in github.calls))

    def test_a_green_stale_bump_moves_in_place_after_merging_main(self):
        commands = self.publish(github := FakeGitHub())
        branch = f"bump-mathlib/{NEW}"
        self.assertIn(["git", "fetch", "--no-tags", "origin", f"refs/heads/{branch}"], commands)
        worktrees = [c for c in commands if c[:3] == ["git", "worktree", "add"]]
        # The candidate starts at the old head; the trusted base is the head with main merged in.
        self.assertEqual([c[-1] for c in worktrees], [OLD_HEAD, MERGED])
        merge = next(c for c in commands if c[:2] == ["git", "merge"])
        self.assertEqual(merge[-1], MAIN)
        merge_kwargs = self.kwargs[commands.index(merge)]
        self.assertTrue(str(merge_kwargs["cwd"]).endswith("/candidate"))
        self.assertEqual(merge_kwargs["env"]["GIT_AUTHOR_NAME"], bl.BOT)
        check = next(c for c in commands if c[0] == "bash")
        self.assertEqual(check[2], check[3])
        self.assertTrue(check[2].endswith("/base"))
        self.assertTrue(check[4].endswith("/candidate"))
        # The same branch moves forward, leased on the exact head read: no new branch or PR.
        self.assertEqual(
            self.pushed(commands),
            [["git", "push", f"--force-with-lease=refs/heads/{branch}:{OLD_HEAD}", "origin",
              f"HEAD:refs/heads/{branch}"]],
        )
        self.assertEqual(self.created(commands), [])
        self.assertEqual(self.closed(commands), [])
        edits = self.edited(commands)
        self.assertEqual(len(edits), 1)
        self.assertEqual(edits[0][3], "7")
        self.assertEqual(edits[0][edits[0].index("--title") + 1], f"chore: bump Mathlib to {TIP[:8]}")
        # Labels are never touched: the PR keeps whatever it carries.
        self.assertFalse(any("label" in arg for c in commands for arg in c))
        self.assertTrue(any("actions/runs/42" in path for path in github.calls))

    def test_the_moved_pr_describes_its_new_target_and_keeps_no_successor_marker(self):
        self.publish(FakeGitHub())
        bodies = self.bodies()
        self.assertEqual(len(bodies), 1)
        self.assertIn(f"commit/{TIP}", bodies[0])
        self.assertIn(f"Retargeted in place from Mathlib {NEW[:8]}", bodies[0])
        self.assertIn(f"`bump-mathlib/{NEW}` keeps this bump's first target", bodies[0])
        self.assertIn("Roadmap: none", bodies[0])
        self.assertEqual(bl.continuations([pr(number=7), pr(number=8, body=bodies[0])]), [])

    def test_a_red_bump_is_never_retargeted(self):
        cut_off = "build cut off: the job was cancelled or timed out before the build finished"
        for name, rows in [
            ("failed", statuses(("build", "failure", "lake build failed"))),
            ("cut off", statuses(("build", "failure", cut_off))),
            ("errored", statuses(("build", "error"))),
            ("running", statuses(("build", "pending"))),
            ("not yet run", statuses(("bump-guard", "success"))),
            ("no statuses", statuses()),
            ("required check pending", statuses(("build", "success"), ("bump-guard", "pending"), ("scope", "success"))),
            ("required check missing", statuses(("build", "success"), ("bump-guard", "success"))),
            ("other check failing", statuses(*GREEN_ROWS, ("main-integration", "failure"))),
            ("truncated", statuses(*GREEN_ROWS, total=150)),
            ("unreadable", RuntimeError("gh api failed")),
            ("rebuild running", (GREEN, checks(("pr-build / sandboxed-build", "in_progress")))),
            ("rebuild queued", (GREEN, checks(("pr-build / pick-runner", "queued")))),
            ("check runs truncated", (GREEN, dict(checks(), total_count=500))),
            ("check runs unreadable", (GREEN, RuntimeError("gh api failed"))),
            ("self-tested", (GREEN, IDLE, ["self-tested"])),
        ]:
            with self.subTest(name):
                rows, runs, labels = (rows + (IDLE, ()))[:3] if isinstance(rows, tuple) else (rows, IDLE, ())
                github = FakeGitHub(age_hours=bl.BUMP_RETARGET_HOURS * 10, statuses=rows,
                                    check_runs=runs, labels=labels)
                commands = self.publish(github)
                self.assert_untouched(commands, github)
                if name != "self-tested":
                    self.assertTrue(any("/status" in path for path in github.calls))

    def test_red_reason_names_the_state(self):
        github = FakeGitHub(statuses=statuses(("build", "failure", "lake build failed")))
        with patch.object(bl, "api", side_effect=github.api):
            self.assertIn("failure (lake build failed)", bl.red_reason(github.old))
        github = FakeGitHub()
        with patch.object(bl, "api", side_effect=github.api):
            self.assertIsNone(bl.red_reason(github.old))

    def test_a_bump_queued_or_held_while_the_retarget_is_prepared_is_not_pushed(self):
        github = FakeGitHub()
        commands = self.publish(github, queue=[set(), {7}])
        self.assertTrue(any(c[0] == "bash" for c in commands))  # it got as far as the pins
        self.assertEqual(self.pushed(commands) + self.edited(commands), [])
        self.assertTrue(any(c[:3] == ["git", "worktree", "remove"] for c in commands))
        github = FakeGitHub()
        prepare = bl.commit_pins

        def held_during_preparation(*args):
            prepare(*args)
            github.old["labels"] = [{"name": "on-hold"}]

        with patch.object(bl, "commit_pins", side_effect=held_during_preparation):
            commands = self.publish(github)
        self.assertTrue(any(c[0] == "bash" for c in commands))
        self.assertEqual(self.pushed(commands) + self.edited(commands), [])

    def test_a_person_written_title_or_description_is_never_replaced(self):
        for name, changes in [
            ("custom title", dict(title="Mathlib bump, held for the pilot")),
            ("custom body", dict(body="Kim's notes")),
            ("dependency bump", dict(head={"sha": OLD_HEAD, "ref": f"bump-dependencies/{NEW}",
                                           "repo": {"full_name": bl.REPO}})),
            ("human author", dict(user={"type": "User"})),
        ]:
            with self.subTest(name):
                github = FakeGitHub(age_hours=1, title=f"chore: bump Mathlib to {OLD[:8]}")
                github.old.update(changes)
                with patch.object(bl, "api", side_effect=github.api):
                    self.assertIsNone(bl.stale_description(github.old))
                self.assertEqual(self.edited(self.publish(github, target="")), [])

    def test_a_fresh_green_bump_is_preserved(self):
        github = FakeGitHub(age_hours=bl.BUMP_RETARGET_HOURS - 1)
        self.assert_untouched(self.publish(github), github)

    def test_a_merge_conflict_with_main_leaves_the_bump_alone(self):
        github = FakeGitHub()
        commands = self.publish(github, merge_error="CONFLICT (content): Merge conflict in X.lean")
        self.assertIn(["git", "merge", "--abort"], commands)
        self.assertEqual(self.pushed(commands), [])
        self.assertEqual(self.edited(commands) + self.created(commands) + self.closed(commands), [])
        self.assertFalse(any(c[0] == "bash" for c in commands))
        # The candidate worktree is still removed.
        self.assertTrue(any(c[:3] == ["git", "worktree", "remove"] for c in commands))

    def test_a_push_refused_for_workflow_changes_leaves_the_bump_alone(self):
        github = FakeGitHub()
        refusal = ("git failed: ! [remote rejected] HEAD -> bump (refusing to allow a GitHub App to "
                   "create or update workflow `.github/workflows/ci.yml` without `workflows` permission)")
        with patch.object(bl, "edit_description") as edit:
            commands = []

            def wrapped(args, **kwargs):
                commands.append(args)
                if args[:2] == ["git", "push"]:
                    raise RuntimeError(refusal)
                if args[:3] == ["git", "rev-parse", "HEAD"]:
                    return MAIN if "cwd" not in kwargs else MERGED
                if args[:3] == ["git", "rev-parse", "FETCH_HEAD"]:
                    return OLD_HEAD
                return ""

            fixtures = Path(__file__).with_name("bump_manifest_fixtures")
            base, upstream = (
                (fixtures / name).read_text() for name in ["base.json", "mathlib.json"]
            )
            with (
                patch.object(bl, "command", side_effect=wrapped),
                patch.object(bl.Path, "read_text", return_value=base),
                patch.object(bl.Path, "write_text"),
                patch.object(bl, "api", side_effect=github.api),
                patch.object(bl, "relationship", return_value="ahead"),
                patch.object(bl, "upstream_file", side_effect=[upstream, "leanprover/lean4:v4.35.0\n"]),
                patch.object(bl, "release_tags", return_value={}),
                patch.object(bl, "queue_waiting", return_value=set()),
            ):
                bl.retarget(7, TIP, 42, MAIN)
            edit.assert_not_called()
            self.assertTrue(any(c[:3] == ["git", "worktree", "remove"] for c in commands))
            # Any other push failure still fails the run.
            refusal = "git failed: ! [rejected] (stale info)"
            with (
                patch.object(bl, "command", side_effect=wrapped),
                patch.object(bl.Path, "read_text", return_value=base),
                patch.object(bl.Path, "write_text"),
                patch.object(bl, "api", side_effect=github.api),
                patch.object(bl, "relationship", return_value="ahead"),
                patch.object(bl, "upstream_file", side_effect=[upstream, "leanprover/lean4:v4.35.0\n"]),
                patch.object(bl, "release_tags", return_value={}),
                patch.object(bl, "queue_waiting", return_value=set()),
                self.assertRaises(RuntimeError),
            ):
                bl.retarget(7, TIP, 42, MAIN)
            edit.assert_not_called()

    def test_a_moved_head_is_not_retargeted(self):
        github = FakeGitHub()
        with (
            patch.object(
                bl, "command", side_effect=lambda args, **kw: NEW_HEAD if args[1] == "rev-parse" else ""
            ) as commands,
            patch.object(bl, "api", side_effect=github.api),
            patch.object(bl, "queue_waiting", return_value=set()),
            patch.object(bl, "relationship", return_value="ahead"),
            patch.object(bl, "release_tags", return_value={}),
        ):
            bl.retarget(7, TIP, 42, MAIN)
        self.assertEqual([c.args[0][:2] for c in commands.call_args_list],
                         [["git", "fetch"], ["git", "rev-parse"]])

    def test_a_held_or_queued_bump_is_not_retargeted(self):
        for name, github, kwargs in [
            ("inserted", FakeGitHub(labels=["bors-staging"]), {}),
            ("waiting", FakeGitHub(), {"waiting": [7]}),
            ("unreadable", FakeGitHub(), {"queue_error": OSError("connection refused")}),
            ("held", FakeGitHub(labels=["hold"]), {}),
            ("on-hold", FakeGitHub(labels=["on-hold"]), {}),
            ("on-hold, stale title", FakeGitHub(labels=["on-hold"], title="chore: bump Mathlib to x"), {}),
        ]:
            with self.subTest(name):
                commands = self.publish(github, **kwargs)
                self.assert_untouched(commands, github)

    def test_a_target_not_ahead_of_the_old_one_is_not_retargeted(self):
        github = FakeGitHub()
        commands = []
        with (
            patch.object(bl, "command", side_effect=lambda args, **kw: commands.append(args) or ""),
            patch.object(bl, "api", side_effect=github.api),
            patch.object(bl, "queue_waiting", return_value=set()),
            patch.object(bl, "relationship", return_value="behind"),
        ):
            bl.retarget(7, OLD, 42, MAIN)
        self.assertEqual(commands, [])
        self.assertFalse(any("actions/runs/" in path for path in github.calls))

    def test_an_interrupted_retitle_is_repaired(self):
        # The push landed but the retitle did not: the title still names an earlier target.
        github = FakeGitHub(age_hours=1, title=f"chore: bump Mathlib to {OLD[:8]}")
        with (
            patch.object(bl, "api", side_effect=github.api),
            patch.object(bl, "select_target", side_effect=AssertionError("no selection")),
        ):
            self.assertEqual(bl.selection(OLD, [github.old], []), (None, True))
        commands = self.publish(github, target="")
        edits = self.edited(commands)
        self.assertEqual(len(edits), 1)
        self.assertEqual(edits[0][edits[0].index("--title") + 1], f"chore: bump Mathlib to {NEW[:8]}")
        self.assertEqual(self.pushed(commands), [])
        self.assertNotIn("Retargeted in place", self.bodies()[0])
        # A title naming the head's target is left alone.
        github = FakeGitHub(age_hours=1)
        self.assertEqual(self.edited(self.publish(github, target="")), [])

    def test_a_legacy_successor_pair_still_closes_the_old_bump(self):
        github = FakeGitHub()
        commands = []
        with (
            patch.object(bl, "command", side_effect=lambda args, **kw: commands.append(args) or OLD),
            patch.object(
                bl.Path,
                "read_text",
                return_value=json.dumps({"packages": [{"name": "mathlib", "rev": OLD}]}),
            ),
            patch.object(bl, "open_bumps", return_value=[github.old, github.new]),
            patch.object(bl, "bump_state", return_value=([github.old, github.new], [])),
            patch.object(bl, "api", side_effect=github.api),
            patch.object(bl, "queue_waiting", return_value=set()),
        ):
            bl.publish("", 0)
        self.assertEqual(
            commands[1:],
            [["gh", "pr", "close", "7", "--repo", bl.REPO, "--comment",
              "Retargeted to #8; the adaptation commits carry over."]],
        )
        github = FakeGitHub(carried="diverged")
        commands.clear()
        with (
            patch.object(bl, "command", side_effect=lambda args, **kw: commands.append(args) or OLD),
            patch.object(
                bl.Path,
                "read_text",
                return_value=json.dumps({"packages": [{"name": "mathlib", "rev": OLD}]}),
            ),
            patch.object(bl, "open_bumps", return_value=[github.old, github.new]),
            patch.object(bl, "bump_state", return_value=([github.old, github.new], [])),
            patch.object(bl, "api", side_effect=github.api),
            patch.object(bl, "queue_waiting", return_value=set()),
        ):
            bl.publish("", 0)
        self.assertEqual(self.closed(commands), [])

    def test_selection_outputs_a_target_only_for_a_green_retargetable_bump(self):
        red = statuses(("build", "failure"))
        for age, chosen, rows, expected in [
            (bl.BUMP_RETARGET_HOURS + 1, run(TIP), GREEN, (run(TIP), True)),
            (bl.BUMP_RETARGET_HOURS - 1, run(TIP), GREEN, (None, False)),
            (bl.BUMP_RETARGET_HOURS + 1, run(NEW), GREEN, (None, False)),
            (bl.BUMP_RETARGET_HOURS + 1, run(TIP), red, (None, False)),
        ]:
            github = FakeGitHub(age_hours=age, statuses=rows)
            with (
                self.subTest(age=age, chosen=chosen["head_sha"], green=rows is GREEN),
                patch.object(bl, "api", side_effect=github.api),
                patch.object(bl, "queue_waiting", return_value=set()),
                patch.object(bl, "select_target", return_value=chosen) as select,
                patch.object(bl, "relationship", side_effect=lambda a, b: "ahead" if a != b else "identical"),
            ):
                self.assertEqual(bl.selection(OLD, [github.old], []), expected)
                if rows is red:
                    select.assert_not_called()
        github = FakeGitHub()
        with patch.object(bl, "select_target", side_effect=AssertionError("no selection")):
            self.assertEqual(bl.selection(OLD, [github.old, github.new], []), (None, True))

    def test_retarget_selection_counts_from_the_old_target(self):
        # A bump stuck on a release commit must move past it, so selection starts at the old
        # target (NEW), not main's pin (OLD), which would select the same release again.
        github = FakeGitHub()
        seen = []
        with (
            patch.object(bl, "api", side_effect=github.api),
            patch.object(bl, "queue_waiting", return_value=set()),
            patch.object(bl, "select_target", side_effect=lambda start: seen.append(start) or run(TIP)),
            patch.object(bl, "relationship", side_effect=lambda a, b: "ahead" if a != b else "identical"),
        ):
            self.assertEqual(bl.selection(OLD, [github.old], []), (run(TIP), True))
        self.assertEqual(seen, [NEW])

    def test_unreadable_queue_status_fails_closed(self):
        with patch.object(bl.urllib.request, "urlopen", side_effect=OSError("down")):
            self.assertIn("unreadable", bl.hold_reason(pr(number=7)))
        malformed = MagicMock()
        malformed.__enter__.return_value.read.return_value = b'{"waiting": {}}'
        with patch.object(bl.urllib.request, "urlopen", return_value=malformed):
            self.assertIn("unreadable", bl.hold_reason(pr(number=7)))
        listed = MagicMock()
        listed.__enter__.return_value.read.return_value = json.dumps(
            {"waiting": {"inputs": [{"number": 7, "head_sha": OLD}]}}
        ).encode()
        with patch.object(bl.urllib.request, "urlopen", return_value=listed):
            self.assertIn("waiting", bl.hold_reason(pr(number=7)))
            self.assertIsNone(bl.hold_reason(pr(number=9)))


class GitRetargetTests(unittest.TestCase):
    """An in-place retarget against real Git repositories; only GitHub and upstream are faked."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="bump-retarget-test-")
        root = Path(self.tmp.name)
        fixtures = Path(__file__).with_name("bump_manifest_fixtures")
        self.base = (fixtures / "base.json").read_text()
        self.upstream = (fixtures / "mathlib.json").read_text()
        self.origin, self.repo = root / "origin.git", root / "repo"
        self.git(root, "init", "--quiet", "--bare", "--initial-branch=main", str(self.origin))
        self.git(root, "clone", "--quiet", str(self.origin), str(self.repo))
        self.git(self.repo, "config", "user.name", "Test")
        self.git(self.repo, "config", "user.email", "test@example.org")
        self.write("lake-manifest.json", self.base)
        self.write("lean-toolchain", "leanprover/lean4:v4.34.0\n")
        self.write("lakefile.toml", "name = \"TauCeti\"\n")
        self.write("TauCeti/A.lean", "theorem a : True := trivial\n")
        self.commit("main")
        self.git(self.repo, "push", "--quiet", "origin", "HEAD:refs/heads/main")
        self.branch = f"bump-mathlib/{NEW}"
        self.git(self.repo, "checkout", "--quiet", "-b", "bump")
        self.write("TauCeti/A.lean", "theorem a : True := by trivial\n")
        self.commit("repair")
        self.head = self.git(self.repo, "rev-parse", "HEAD")
        self.git(self.repo, "push", "--quiet", "origin", f"HEAD:refs/heads/{self.branch}")
        self.git(self.repo, "checkout", "--quiet", "main")
        self.gh = []

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def git(cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, check=True, text=True,
                              capture_output=True).stdout.strip()

    def write(self, name, text):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self, message):
        self.git(self.repo, "add", "-A")
        self.git(self.repo, "commit", "--quiet", "-m", message)

    def api(self, path):
        if path == f"repos/{bl.REPO}/pulls/7":
            return pr(number=7, state="open", title=f"chore: bump Mathlib to {NEW[:8]}", body=BODY,
                      head={"sha": self.head, "ref": self.branch, "repo": {"full_name": bl.REPO}})
        if path.startswith(f"repos/{bl.REPO}/contents/lake-manifest.json?ref="):
            return content(NEW)
        if path.startswith(f"repos/{bl.REPO}/commits/{self.head}/status"):
            return GREEN
        if path.startswith(f"repos/{bl.REPO}/commits/{self.head}/check-runs"):
            return IDLE
        if path.startswith(f"repos/{bl.MATHLIB}/git/commits/"):
            stamp = bl.time.time() - 100 * 3600
            return {"committer": {"date": datetime.fromtimestamp(stamp, timezone.utc).isoformat()}}
        if path.startswith(f"repos/{bl.MATHLIB}/actions/runs/"):
            return run(TIP)
        raise AssertionError(f"unexpected read {path}")

    def retarget(self):
        real = bl.command

        def command(args, **kwargs):
            if args[0] == "gh":
                self.gh.append(args)
                return ""
            if args[0] == "bash":  # check-bump.sh reads upstream over the network
                return ""
            return real(args, **kwargs)

        main = self.git(self.repo, "rev-parse", "HEAD")
        cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            with (
                patch.object(bl, "command", side_effect=command),
                patch.object(bl, "api", side_effect=self.api),
                patch.object(bl, "upstream_file",
                             side_effect=[self.upstream, "leanprover/lean4:v4.35.0\n"]),
                patch.object(bl, "release_tags", return_value={}),
                patch.object(bl, "queue_waiting", return_value=set()),
                patch.object(bl, "relationship", return_value="ahead"),
            ):
                bl.retarget(7, TIP, 42, main)
        finally:
            os.chdir(cwd)
        return main

    def remote_head(self):
        return self.git(self.origin, "rev-parse", f"refs/heads/{self.branch}")

    def test_the_branch_moves_forward_with_main_merged_and_the_pins_moved(self):
        self.write("TauCeti/B.lean", "theorem b : True := trivial\n")
        self.commit("main moves")
        self.git(self.repo, "push", "--quiet", "origin", "HEAD:refs/heads/main")
        main = self.retarget()
        tip = self.remote_head()
        self.assertNotEqual(tip, self.head)
        merge = self.git(self.origin, "rev-parse", f"{tip}^")
        self.assertEqual(self.git(self.origin, "rev-parse", f"{merge}^1"), self.head)
        self.assertEqual(self.git(self.origin, "rev-parse", f"{merge}^2"), main)
        self.assertEqual(self.git(self.origin, "show", "-s", "--format=%an", tip), bl.BOT)
        self.assertEqual(self.git(self.origin, "show", "-s", "--format=%an", merge), bl.BOT)
        self.assertEqual(
            self.git(self.origin, "diff", "--name-only", merge, tip).split(),
            ["lake-manifest.json", "lean-toolchain"],
        )
        self.assertEqual(bl.pin(json.loads(self.git(self.origin, "show", f"{tip}:lake-manifest.json"))), TIP)
        self.assertEqual(self.git(self.origin, "show", f"{tip}:lean-toolchain"), "leanprover/lean4:v4.35.0")
        self.assertEqual(self.git(self.origin, "show", f"{tip}:TauCeti/A.lean"), "theorem a : True := by trivial")
        self.assertEqual(self.git(self.origin, "show", f"{tip}:TauCeti/B.lean"), "theorem b : True := trivial")
        self.assertEqual([c[:4] for c in self.gh], [["gh", "pr", "edit", "7"]])
        self.assertEqual(len(self.git(self.repo, "worktree", "list").splitlines()), 1)

    def test_a_branch_already_containing_main_gets_only_the_pin_commit(self):
        self.retarget()
        tip = self.remote_head()
        self.assertEqual(self.git(self.origin, "rev-parse", f"{tip}^"), self.head)

    def test_a_conflict_with_main_changes_nothing(self):
        self.write("TauCeti/A.lean", "theorem a : True := by exact trivial\n")
        self.commit("main conflicts")
        self.git(self.repo, "push", "--quiet", "origin", "HEAD:refs/heads/main")
        self.retarget()
        self.assertEqual(self.remote_head(), self.head)
        self.assertEqual(self.gh, [])
        self.assertEqual(len(self.git(self.repo, "worktree", "list").splitlines()), 1)

    def test_a_push_racing_the_retarget_is_refused(self):
        other = Path(self.tmp.name) / "other"
        self.git(Path(self.tmp.name), "clone", "--quiet", "--branch", self.branch, str(self.origin), str(other))
        self.git(other, "-c", "user.name=W", "-c", "user.email=w@example.org", "commit", "--quiet",
                 "--allow-empty", "-m", "worker repair")
        self.git(other, "push", "--quiet", "origin", f"HEAD:refs/heads/{self.branch}")
        raced = self.remote_head()
        # The PR read and the fetch still report the old head, as if the worker pushed just
        # after them: only the push's lease stops the retarget.
        with self.assertRaisesRegex(RuntimeError, r"(?s)git failed: .*stale info"):
            self.retarget_with_stale_fetch()
        self.assertEqual(self.remote_head(), raced)
        self.assertEqual(self.gh, [])

    def retarget_with_stale_fetch(self):
        """Run the retarget as if the fetch saw the old head, so only the lease can stop it."""
        real = bl.command

        def command(args, **kwargs):
            if args[:3] == ["git", "rev-parse", "FETCH_HEAD"]:
                return self.head
            return real(args, **kwargs)

        with patch.object(bl, "command", side_effect=command):
            return self.retarget()


if __name__ == "__main__":
    unittest.main()
