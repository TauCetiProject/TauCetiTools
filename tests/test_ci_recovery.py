"""Exercise recovery decisions and dispatches against GitHub-shaped responses."""

import importlib.util
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

SCRIPTS = Path(__file__).parents[1] / "tauceti_tools/assets/scripts"
sys.path.insert(0, str(SCRIPTS))
spec = importlib.util.spec_from_file_location("ci_recovery", SCRIPTS / "ci_recovery.py")
recovery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recovery)

OLD, NOW = "2026-10-21T05:00:00Z", recovery.timestamp("2026-10-28T18:00:00Z")
HEAD = "a" * 40


def run(**changes):
    return dict(
        id=10,
        head_sha=HEAD,
        display_title="pr-build pr=1 head=" + HEAD,
        pull_requests=[],
        status="completed",
        conclusion="failure",
        created_at=OLD,
        updated_at=OLD,
        **changes,
    )


class GitHub:
    def __init__(
        self,
        *,
        live=None,
        fresh_live=None,
        manual=None,
        current=None,
        build=False,
        history=None,
        manual_event="workflow_dispatch",
    ):
        self.live, self.fresh_live, self.manual = live, fresh_live, manual
        self.current = current or dict(state="open", draft=False, head=dict(sha=HEAD))
        self.build = build
        self.history = [run()] if history is None else history
        self.manual_event = manual_event
        self.active_reads = 0
        self.writes = []

    def graphql(self, query, variables):
        if query == recovery.CURRENT:
            return dict(
                repository=dict(
                    pullRequest=dict(
                        state=self.current["state"].upper(),
                        isDraft=self.current["draft"],
                        headRefOid=self.current["head"]["sha"],
                    ),
                    object=dict(status=dict(contexts=[dict(context="build", state="SUCCESS")] if self.build else [])),
                )
            )
        pull = dict(
            number=1,
            headRefOid=HEAD,
            isDraft=False,
            updatedAt=OLD,
            commits=dict(nodes=[dict(commit=dict(oid=HEAD, status=None))]),
        )
        return dict(
            repository=dict(
                defaultBranchRef=dict(name="main"),
                pullRequests=dict(nodes=[pull], pageInfo=dict(hasNextPage=False, endCursor=None)),
            )
        )

    def request(self, method, path, data=None):
        if method == "POST":
            self.writes.append((path, data))
            return None
        if "/pulls/" in path:
            return self.current
        if "/commits/" in path:
            return dict(
                total_count=int(self.build), statuses=[dict(context="build", state="SUCCESS")] if self.build else []
            )
        if "status=" in path:
            self.active_reads += 1
            live = self.fresh_live if self.active_reads > 5 else self.live
            return dict(workflow_runs=[live] if live and "status=in_progress" in path else [])
        if "event=" in path:
            live = self.fresh_live or self.manual
            return dict(workflow_runs=[live] if live and f"event={self.manual_event}&" in path else [])
        if path == "repos/owner/project/actions/runs/10":
            return self.history[0] if self.history else run()
        return dict(workflow_runs=self.history)


class LostRunnerGitHub(GitHub):
    def __init__(self):
        super().__init__()
        self.source = self.history[0]
        self.source.update(event="pull_request_target", path=".github/workflows/pr-build.yml",
                           repository={"full_name": "owner/project"}, run_attempt=1,
                           updated_at="2026-10-28T17:50:00Z")
        self.job = dict(id=19, name="pr-build / sandboxed-build", status="completed", conclusion="failure",
                        runner_name="fleet-0123456789ab-0123456789abcdef", head_sha=HEAD, run_id=10, run_attempt=1,
                        check_run_url="https://api.github.com/repos/owner/project/check-runs/19",
                        steps=[dict(name="Build", status="in_progress", conclusion=None),
                               dict(name="Report build and bump-guard statuses to the PR head commit",
                                    status="pending", conclusion=None)])
        self.jobs = dict(total_count=1, jobs=[self.job])
        self.rows = [dict(annotation_level="failure", path=".github", start_line=1, end_line=1,
                          title="", message=recovery.LOSS_MESSAGE)]
        self.probes = []
        self.labels = []
        self.refreshed = self.source

    def request(self, method, path, data=None):
        if path.endswith("/runs/10/attempts/1/jobs?per_page=100"):
            self.probes.append("jobs")
            return self.jobs
        if path.endswith("/check-runs/19/annotations?per_page=100"):
            self.probes.append("annotations")
            return self.rows
        if path.endswith("/actions/runs/11"):
            return self.fresh_live
        if path.endswith("/actions/runs/10"):
            return self.refreshed
        return super().request(method, path, data)

    def graphql(self, query, variables):
        data = super().graphql(query, variables)
        repo = data["repository"]
        if query == recovery.CURRENT:
            repo["pullRequest"]["labels"] = dict(nodes=[dict(name=n) for n in self.labels])
        else:
            repo["pullRequests"]["nodes"][0]["labels"] = dict(nodes=[])
        return data


class RunnerLossTests(unittest.TestCase):
    def sweep(self, api, limit=20, **options):
        return recovery.recover(api, "owner/project", now=NOW, cleanup=False, apply=True,
                                runner_loss_limit=limit, **options)

    def test_shorter_grace_is_opt_in_and_does_not_change_dispatch_inputs(self):
        api = LostRunnerGitHub()
        self.assertEqual(self.sweep(api, 0), [])
        self.assertEqual(api.probes, [])
        self.assertTrue(self.sweep(api)[0]["expedited_runner_loss"])
        self.assertEqual(api.probes, ["jobs", "annotations"])
        self.assertEqual(api.writes, [("repos/owner/project/actions/workflows/pr-build.yml/dispatches",
                                      dict(ref="main", inputs=dict(pr="1")))])
        api = LostRunnerGitHub()
        api.source.update(updated_at=OLD)
        self.assertNotIn("expedited_runner_loss", self.sweep(api)[0])
        self.assertEqual(api.probes, [])

    def test_only_exact_first_attempt_after_grace(self):
        for changes in (dict(updated_at="2026-10-28T17:50:01Z"), dict(run_attempt=2), dict(head_sha="b" * 40),
                        dict(display_title="pr-build 1"), dict(event="workflow_dispatch"), dict(conclusion="success"),
                        dict(repository={"full_name": "other/repo"}), dict(pull_requests=[dict(number=2)])):
            api = LostRunnerGitHub()
            api.source.update(changes)
            self.assertEqual(self.sweep(api), [], changes)
            self.assertEqual(api.probes, [])

    def test_ambiguous_jobs_forged_markers_and_failures_keep_full_grace(self):
        for changes in (dict(run_attempt=2), dict(run_id=11), dict(head_sha="b" * 40), dict(steps=[]),
                        dict(name="sandboxed-build"), dict(check_run_url="https://example.test"),
                        dict(runner_name="GitHub Actions 1"), dict(status="in_progress")):
            api = LostRunnerGitHub()
            api.job.update(changes)
            self.assertEqual(self.sweep(api), [], changes)
            self.assertEqual(api.probes, ["jobs"])
        for changes in (dict(annotation_level="warning"), dict(path="file.lean"), dict(message="failure"),
                        dict(start_line=2), dict(title="test")):
            api = LostRunnerGitHub()
            api.rows[0].update(changes)
            self.assertEqual(self.sweep(api), [], changes)
        api = LostRunnerGitHub()
        api.rows *= 2
        self.assertEqual(self.sweep(api), [])
        api = LostRunnerGitHub()
        api.jobs["total_count"] = 2
        self.assertEqual(self.sweep(api), [])
        api.jobs["jobs"].append(dict(api.job, id=22))
        self.assertEqual(self.sweep(api), [])
        api = LostRunnerGitHub()
        api.job["steps"].append(dict(name="Lint", status="completed", conclusion="failure"))
        self.assertEqual(self.sweep(api), [])
        api = LostRunnerGitHub()
        api.job["steps"][-1].update(status="completed", conclusion="success")
        self.assertEqual(self.sweep(api), [])

    def test_fresh_rerun_replacement_and_changed_routing_win(self):
        api = LostRunnerGitHub()
        api.refreshed = dict(api.source, run_attempt=2)
        self.assertEqual(self.sweep(api), [])
        for state in ("queued", "completed"):
            api = LostRunnerGitHub()
            api.fresh_live = dict(api.source, event="workflow_dispatch", id=11, status=state,
                                  display_title="pr-build 1", head_sha="b" * 40)
            self.assertEqual(self.sweep(api), [])
        for label in ("on-hold", "self-tested", "bors-staging", "ready-to-merge"):
            api = LostRunnerGitHub()
            api.labels = [label]
            self.assertEqual(self.sweep(api), [], label)
        api = LostRunnerGitHub()
        api.build = True
        self.assertEqual(self.sweep(api), [])

    def test_sandbox_cannot_be_running_after_pending_report(self):
        api = LostRunnerGitHub()
        api.job["steps"].reverse()
        self.assertEqual(self.sweep(api), [])
        self.assertEqual(api.probes, ["jobs"])

    def test_missing_step_conclusion_cannot_prove_interruption(self):
        api = LostRunnerGitHub()
        del api.job["steps"][0]["conclusion"]
        self.assertEqual(self.sweep(api), [])
        self.assertEqual(api.probes, ["jobs"])

    def test_loss_reserve_excludes_exact_floor_and_blocks_refresh(self):
        api = LostRunnerGitHub()
        bucket = {"remaining": 50}
        api.stats = {"read": {"buckets": {"core": bucket}}}
        self.assertEqual(self.sweep(api, api_reserve=50), [])
        self.assertEqual(api.probes, [])
        bucket["remaining"] = 51
        original = api.request

        def counted(method, path, data=None):
            if "head_sha=" in path and api.probes:
                bucket["remaining"] = 50
            return original(method, path, data)

        with patch.object(api, "request", side_effect=counted) as calls:
            self.assertEqual(self.sweep(api, api_reserve=50), [])
        self.assertEqual(api.probes, ["jobs", "annotations"])
        self.assertFalse(any(c.args[1].endswith("/runs/10") for c in calls.call_args_list))
        self.assertEqual(api.writes, [])

    def test_negative_evidence_also_spends_probe_limit(self):
        api = LostRunnerGitHub()
        api.rows = []
        inventory = api.graphql(recovery.INVENTORY, {})["repository"]["pullRequests"]["nodes"]
        with patch.object(recovery, "inventory", return_value=("main", inventory * 3)):
            self.assertEqual(self.sweep(api, limit=1), [])
        self.assertEqual(api.probes, ["jobs", "annotations"])

    def test_loss_probe_at_floor_stops_next_history_read(self):
        api = LostRunnerGitHub()
        bucket = {"remaining": 51}
        api.stats = {"read": {"buckets": {"core": bucket}}}
        inventory = api.graphql(recovery.INVENTORY, {})["repository"]["pullRequests"]["nodes"]
        original = api.request

        def counted(method, path, data=None):
            if "/attempts/" in path:
                bucket["remaining"] = 50
            return original(method, path, data)

        with patch.object(recovery, "inventory", return_value=("main", inventory * 2)), \
                patch.object(api, "request", side_effect=counted) as calls:
            self.assertEqual(self.sweep(api, api_reserve=50), [])
        self.assertEqual(sum("head_sha=" in c.args[1] for c in calls.call_args_list), 1)

    def test_old_dispatch_rerun_not_in_created_since_refresh(self):
        api = LostRunnerGitHub()
        api.source.update(created_at="2026-10-28T17:25:00Z")
        older = dict(api.source, id=12, event="workflow_dispatch", head_sha="b" * 40,
                     display_title="pr-build 1", created_at="2026-10-28T17:01:00Z",
                     updated_at="2026-10-28T17:02:00Z")
        newer = dict(older, id=13, created_at="2026-10-28T17:10:00Z", updated_at="2026-10-28T17:11:00Z")
        original = api.request

        def route(method, path, data=None):
            if "event=workflow_dispatch" in path:
                return dict(workflow_runs=[] if api.probes else [newer, older])
            if path.endswith("/runs/12"):
                return dict(older, run_attempt=2, updated_at="2026-10-28T17:57:00Z")
            if path.endswith("/runs/13"):
                return newer
            return original(method, path, data)

        with patch.object(api, "request", side_effect=route) as calls:
            self.assertEqual(self.sweep(api), [])
        self.assertTrue(any(c.args[1].endswith("/runs/12") for c in calls.call_args_list))
        self.assertEqual(api.writes, [])

    def test_bad_matching_refresh_time_restores_grace(self):
        source = LostRunnerGitHub().source
        overlap = dict(source, id=71, run_started_at="2026-10-28T17:20:00Z",
                       updated_at="2026-10-28T17:30:00Z")
        self.assertFalse(recovery.unchanged_loss([source, overlap], source, 1, HEAD))
        peer = dict(source, id=71, updated_at="broken")
        self.assertFalse(recovery.unchanged_loss([source, peer], source, 1, HEAD))

    def test_refresh_stops_at_budget_before_dispatch(self):
        for budget in range(11, 15):
            api = LostRunnerGitHub()
            api.stats = {"read": {"requests": 0}}
            original = api.request

            def counted(method, path, data=None, api=api, original=original):
                api.stats["read"]["requests"] += 1
                return original(method, path, data)

            with patch.object(api, "request", side_effect=counted):
                self.assertEqual(self.sweep(api, api_budget=budget), [])
            self.assertLessEqual(api.stats["read"]["requests"], budget)
            self.assertEqual(api.writes, [])

    def test_probe_errors_and_shared_quota_defer(self):
        api = LostRunnerGitHub()
        with patch.object(recovery, "unacquired", side_effect=recovery.APIError("GET", "jobs", 403, {})):
            self.assertEqual(self.sweep(api), [])
        api.stats = {"read": {"requests": 0}}
        original = api.request

        def counted(method, path, data=None):
            if "/jobs?" in path:
                api.stats["read"]["requests"] += 1
            return original(method, path, data)

        with patch.object(api, "request", side_effect=counted):
            self.assertEqual(self.sweep(api, api_budget=1), [])
        self.assertEqual(api.probes, ["jobs"])
        self.assertEqual(api.writes, [])


class RecoveryTests(unittest.TestCase):
    def recover(self, api, **kwargs):
        return recovery.recover(api, "owner/project", now=NOW, cleanup=False, **kwargs)

    def test_old_missing_result_dispatches_default_branch_and_dry_run_does_not_write(self):
        for history in ([run()], []):
            with self.subTest(history=history):
                api = GitHub(history=history)
                self.assertEqual(self.recover(api)[0]["previous_run"], 10 if history else None)
                self.assertEqual(api.writes, [])
                self.recover(api, apply=True)
                self.assertEqual(
                    api.writes,
                    [
                        (
                            "repos/owner/project/actions/workflows/pr-build.yml/dispatches",
                            dict(ref="main", inputs=dict(pr="1")),
                        )
                    ],
                )

    def test_running_manual_replacement_on_main_sha_and_racing_replacement_are_skipped(self):
        live = run()
        live.update(head_sha="b" * 40, display_title="pr-build 1", status="in_progress", conclusion=None)
        for kwargs in (dict(live=live), dict(fresh_live=live)):
            with self.subTest(kwargs=kwargs):
                api = GitHub(**kwargs)
                self.assertEqual(self.recover(api, apply=True), [])
                self.assertEqual(api.writes, [])

    def test_closed_moved_draft_and_late_status_do_not_rebuild(self):
        for changes in (dict(state="closed"), dict(head=dict(sha="b" * 40)), dict(draft=True), {}):
            with self.subTest(changes=changes):
                current = dict(state="open", draft=False, head=dict(sha=HEAD))
                current.update(changes)
                api = GitHub(current=current, build=not changes)
                self.assertEqual(self.recover(api, apply=True), [])
                self.assertEqual(api.writes, [])

    def test_recent_manual_attempt_gets_replay_grace_without_a_new_retry_ledger(self):
        manual = run()
        manual.update(
            id=11,
            head_sha="b" * 40,
            display_title="pr-build 1",
            created_at="2026-10-28T17:30:00Z",
            updated_at="2026-10-28T17:35:00Z",
        )
        for event in ("workflow_dispatch", "repository_dispatch"):
            api = GitHub(manual=manual, manual_event=event)
            self.assertEqual(self.recover(api, apply=True), [])
            self.assertEqual(api.writes, [])

    def test_inventory_paginates_and_excludes_built_and_draft_prs(self):
        missing = dict(
            number=1, headRefOid=HEAD, isDraft=False, commits=dict(nodes=[dict(commit=dict(oid=HEAD, status=None))])
        )
        built = dict(
            number=2,
            headRefOid=HEAD,
            isDraft=False,
            commits=dict(
                nodes=[dict(commit=dict(oid=HEAD, status=dict(contexts=[dict(context="build", state="SUCCESS")])))]
            ),
        )
        api = GitHub()
        pages = [
            dict(nodes=[built], pageInfo=dict(hasNextPage=True, endCursor="next")),
            dict(nodes=[dict(missing, isDraft=True), missing], pageInfo=dict(hasNextPage=False)),
        ]
        with patch.object(
            api,
            "graphql",
            side_effect=[dict(repository=dict(defaultBranchRef=dict(name="main"), pullRequests=p)) for p in pages],
        ) as query:
            self.assertEqual(recovery.inventory(api, "owner/project"), ("main", [missing]))
        self.assertEqual(query.call_args.args[1]["after"], "next")

    def test_self_tested_label_is_owned_by_existing_assessment_not_recovery(self):
        pull = dict(number=7, labels=dict(nodes=[dict(name="self-tested")]))
        self.assertTrue(recovery.has_preflight(pull, dict(status=None)))
        self.assertFalse(recovery.has_preflight(dict(pull, labels=dict(nodes=[])), dict(status=None)))
        for label in ("full-lint", "lint-repair"):
            other = dict(pull, labels=dict(nodes=[dict(name="self-tested"), dict(name=label)]))
            self.assertFalse(recovery.has_preflight(other, dict(status=None)))

    def test_dead_pending_status_does_not_count_as_a_finished_build(self):
        pull = dict(number=1)
        for state in ("PENDING", "pending", ""):
            with self.subTest(state=state):
                self.assertFalse(
                    recovery.has_preflight(pull, dict(status=dict(contexts=[dict(context="build", state=state)])))
                )
        for state in ("SUCCESS", "FAILURE", "ERROR"):
            with self.subTest(state=state):
                self.assertTrue(
                    recovery.has_preflight(pull, dict(status=dict(contexts=[dict(context="build", state=state)])))
                )

    def test_abandoned_pending_status_is_recovered_but_a_live_run_is_not(self):
        class Pending(GitHub):
            def graphql(self, query, variables):
                value = super().graphql(query, variables)
                if query == recovery.CURRENT:
                    value["repository"]["object"] = dict(status=dict(contexts=[dict(context="build", state="PENDING")]))
                return value

        api = Pending()
        self.assertEqual(len(self.recover(api, apply=True)), 1)
        self.assertEqual(len(api.writes), 1)
        active = run()
        active.update(status="in_progress")
        api = Pending(live=active)
        self.assertEqual(self.recover(api, apply=True), [])
        self.assertEqual(api.writes, [])

    def test_default_sweep_has_no_count_cap_and_explicit_limit_is_optional(self):
        pulls = [dict(number=number, headRefOid=HEAD, updatedAt=OLD) for number in range(1, 26)]
        for options, expected in (({}, 25), ({"limit": 0}, 25), ({"limit": 2}, 2)):
            with self.subTest(options=options):
                api = GitHub()
                with (
                    patch.object(recovery, "inventory", return_value=("main", pulls)),
                    patch.object(recovery, "still_missing", return_value=True),
                ):
                    selected = self.recover(api, apply=True, **options)
                self.assertEqual(len(selected), expected)
                self.assertEqual(len(api.writes), expected)

    def test_shared_api_reserve_stops_dispatch_and_next_pass_can_resume(self):
        api = GitHub()
        api.stats = {"read": {"buckets": {"core": {"remaining": "1499"}}}}
        self.assertEqual(self.recover(api, apply=True, api_reserve=1500), [])
        self.assertEqual(api.writes, [])
        api.stats["read"]["buckets"]["core"]["remaining"] = "5000"
        self.assertEqual(len(self.recover(api, apply=True, api_reserve=1500)), 1)
        self.assertEqual(len(api.writes), 1)

    def test_pass_budget_caps_the_sweepers_share_of_the_installation(self):
        api = GitHub()
        api.stats = {"read": {"requests": 1500, "buckets": {"core": {"remaining": "6000"}}}}
        self.assertEqual(self.recover(api, apply=True, api_reserve=1500, api_budget=1500), [])
        self.assertEqual(api.writes, [])
        api.stats["read"]["requests"] = 10
        self.assertEqual(len(self.recover(api, apply=True, api_reserve=1500, api_budget=1500)), 1)

    def test_ignored_label_events_do_not_block_recovery(self):
        ignored = run()
        ignored.update(display_title="Ignored label event 12", status="in_progress")
        api = GitHub(live=ignored, history=[ignored])
        self.assertEqual(len(self.recover(api, apply=True)), 1)
        self.assertEqual(len(api.writes), 1)

    def test_dispatch_rejection_fails_visibly_without_repeating_the_post(self):
        api = GitHub()
        original = api.request

        def request(method, path, data=None):
            if method == "POST":
                raise recovery.APIError(method, path, 403, {"message": "Actions write permission missing"})
            return original(method, path, data)

        with patch.object(api, "request", side_effect=request) as calls, self.assertRaises(recovery.APIError):
            self.recover(api, apply=True)
        self.assertEqual(sum(call.args[0] == "POST" for call in calls.call_args_list), 1)


def queued(**changes):
    value = run()
    value.update(
        status="queued", conclusion=None, run_attempt=1, event="pull_request_target",
        path=".github/workflows/pr-build.yml", repository=dict(full_name="owner/project"),
    )
    value.update(changes)
    return value


class AcquisitionGitHub(GitHub):
    def __init__(self, *, jobs=None, current_run=None, cancellation=None, fresh_jobs=None, after_cancel=None, **kwargs):
        live = kwargs.pop("live", queued())
        super().__init__(live=live, history=[live], **kwargs)
        self.current_run = live if current_run is None else current_run
        self.jobs = dict(total_count=0, jobs=[]) if jobs is None else jobs
        self.fresh_jobs, self.job_reads = fresh_jobs, 0
        self.cancellation = cancellation
        self.after_cancel = after_cancel
        for response in [self.jobs, self.fresh_jobs]:
            if response:
                for index, job in enumerate(response.get("jobs", []), 1):
                    job.setdefault("id", index)

    def request(self, method, path, data=None):
        if method == "GET" and "/attempts/" in path and "/jobs?" in path:
            self.job_reads += 1
            return self.fresh_jobs if self.job_reads > 1 and self.fresh_jobs is not None else self.jobs
        if method == "GET" and path == "repos/owner/project/actions/runs/10":
            return self.current_run
        if method == "GET" and "status=" in path:
            return dict(workflow_runs=[self.live] if f"status={self.live['status']}&" in path else [])
        if method == "POST" and path.endswith(("/cancel", "/force-cancel")):
            self.writes.append((path, data))
            if self.cancellation:
                raise self.cancellation
            if self.after_cancel:
                self.current_run = self.live = self.after_cancel
            return None
        return super().request(method, path, data)


class AcquisitionTests(unittest.TestCase):
    def recover(self, api, **kwargs):
        return recovery.recover(api, "owner/project", now=NOW, cleanup=False, **kwargs)

    def test_stale_empty_run_is_cancelled_and_replaced_and_dry_run_is_read_only(self):
        for apply in [False, True]:
            api = AcquisitionGitHub()
            selected = self.recover(api, apply=apply)
            self.assertEqual(len(selected), 1)
            self.assertEqual(selected[0]["dispatched"], apply)
            self.assertEqual(len(api.writes), 2 if apply else 0)
            if apply:
                self.assertTrue(api.writes[0][0].endswith("/cancel"))
                self.assertTrue(api.writes[1][0].endswith("/dispatches"))

    def test_completed_attempt_shell_and_uncancellable_empty_shell_do_not_reserve_forever(self):
        terminal = [dict(status="completed", runner_id=7, runner_name="old-picker"),
                    dict(status="completed", conclusion="cancelled", runner_id=0)]
        for message in ["Cannot cancel a workflow run that has not yet queued.",
                        "Cannot cancel a workflow run that has not been queued yet."]:
            error = recovery.APIError("POST", "cancel", 409, dict(message=message))
            for jobs in [[], terminal]:
                with self.subTest(jobs=jobs, message=message):
                    api = AcquisitionGitHub(jobs=dict(total_count=len(jobs), jobs=jobs), cancellation=error)
                    self.assertEqual(len(self.recover(api, apply=True)), 1)
                    self.assertEqual([p.rsplit("/", 1)[-1] for p, _ in api.writes],
                                     ["cancel", "force-cancel", "dispatches"])

    def test_fresh_queued_attempt_and_changed_attempt_are_protected(self):
        for run in [queued(updated_at="2026-10-28T17:30:00Z"), queued(run_attempt=2)]:
            with self.subTest(run=run):
                api = AcquisitionGitHub(current_run=run)
                self.assertEqual(self.recover(api, apply=True), [])
                self.assertEqual(api.writes, [])

    def test_acquired_jobs_and_incomplete_or_unknown_job_observations_are_protected(self):
        cases = [
            dict(total_count=1, jobs=[dict(status="in_progress", runner_id=7)]),
            dict(total_count=1, jobs=[dict(status="queued", runner_name="acquired")]),
            dict(total_count=1, jobs=[dict(status="pending", runner_id=0)]),
            dict(total_count=1, jobs=[dict(status="queued", runner_id=0)]),
            dict(total_count=2, jobs=[dict(status="queued", runner_id=0)]),
            dict(total_count=1, jobs=[dict(status="unknown")]),
            dict(total_count=2, jobs=[dict(id=1, status="queued"), dict(id=1, status="queued")]),
            dict(total_count=1, jobs=[dict(status="queued", run_attempt=2)]),
        ]
        for jobs in cases:
            with self.subTest(jobs=jobs):
                api = AcquisitionGitHub(jobs=jobs)
                self.assertEqual(self.recover(api, apply=True), [])
                self.assertEqual(api.writes, [])

    def test_completed_picker_and_waiting_sandbox_keep_their_queue_position(self):
        jobs = [dict(status="completed", runner_id=7), dict(status="queued", runner_id=0)]
        api = AcquisitionGitHub(jobs=dict(total_count=2, jobs=jobs))
        self.assertEqual(self.recover(api, apply=True), [])
        self.assertEqual(api.writes, [])

    def test_old_native_concurrency_wait_is_not_an_abandoned_attempt(self):
        for status in ["pending", "waiting"]:
            with self.subTest(status=status):
                api = AcquisitionGitHub(live=queued(status=status))
                self.assertEqual(self.recover(api, apply=True), [])
                self.assertEqual(api.writes, [])
                self.assertEqual(api.job_reads, 0)
                api = AcquisitionGitHub(current_run=queued(status=status))
                self.assertEqual(self.recover(api, apply=True), [])
                self.assertEqual(api.writes, [])
                self.assertEqual(api.job_reads, 0)

    def test_acquisition_racing_inventory_prevents_dispatch(self):
        api = AcquisitionGitHub(fresh_jobs=dict(total_count=1, jobs=[dict(status="in_progress", runner_id=7)]))
        self.assertEqual(self.recover(api, apply=True), [])
        self.assertEqual([p.rsplit("/", 1)[-1] for p, _ in api.writes], ["cancel"])

    def test_cancel_transition_does_not_restart_grace_but_a_new_attempt_does(self):
        for attempt, count in [(1, 1), (2, 0)]:
            with self.subTest(attempt=attempt):
                current = queued(run_attempt=attempt, updated_at="2026-10-28T17:59:30Z")
                api = AcquisitionGitHub(after_cancel=current)
                self.assertEqual(len(self.recover(api, apply=True)), count)

    def test_next_pass_recovers_a_cancelled_unstarted_build_without_waiting_another_grace(self):
        completed = queued(status="completed", conclusion="cancelled", updated_at="2026-10-28T17:59:30Z")
        for acquired, count in [(0, 1), (7, 0)]:
            with self.subTest(acquired=acquired):
                jobs = [dict(name="pick-runner / pick", status="completed", runner_id=7),
                        dict(name="sandboxed-build", status="completed", runner_id=acquired)]
                api = AcquisitionGitHub(live=completed, jobs=dict(total_count=2, jobs=jobs))
                self.assertEqual(len(self.recover(api, apply=True)), count)

    def test_unknown_cancellation_conflict_or_ambiguous_post_does_not_dispatch_or_retry(self):
        for status, message in [(409, "another conflict"), (503, "lost response"), (0, "network failure")]:
            with self.subTest(status=status):
                api = AcquisitionGitHub(cancellation=recovery.APIError("POST", "cancel", status, dict(message=message)))
                self.assertEqual(self.recover(api, apply=True), [])
                self.assertEqual([p.rsplit("/", 1)[-1] for p, _ in api.writes], ["cancel"])

    def test_staging_is_owned_by_its_controller(self):
        staging = queued(event="repository_dispatch", display_title="bors branch=main batch=415 head=" + HEAD)
        api = AcquisitionGitHub(live=staging)
        self.assertEqual(self.recover(api, apply=True), [])
        self.assertEqual(api.job_reads, 0)
        self.assertEqual(api.writes, [])

    def test_obsolete_queue_cleanup_also_runs_when_no_pr_needs_another_build(self):
        api = AcquisitionGitHub()
        with patch.object(recovery, "inventory", return_value=("main", [])):
            self.assertEqual(self.recover(api, apply=True), [])
        self.assertEqual([p.rsplit("/", 1)[-1] for p, _ in api.writes], ["cancel"])

    def test_late_status_after_active_recheck_does_not_dispatch(self):
        api = AcquisitionGitHub()
        with patch.object(recovery, "still_missing", side_effect=[True, False]):
            self.assertEqual(self.recover(api, apply=True), [])
        self.assertEqual([p.rsplit("/", 1)[-1] for p, _ in api.writes], ["cancel"])

    def test_acquired_old_head_does_not_block_a_new_head(self):
        live = queued(status="in_progress", head_sha="b" * 40, display_title="pr-build pr=1 head=" + "b" * 40)
        api = AcquisitionGitHub(live=live, jobs=dict(total_count=1, jobs=[dict(status="in_progress", runner_id=7)]))
        api.history = []
        self.assertEqual(len(self.recover(api, apply=True)), 1)
        self.assertEqual([p.rsplit("/", 1)[-1] for p, _ in api.writes], ["dispatches"])

    def test_cancelling_a_paginated_inventory_does_not_skip_the_next_page(self):
        class Paginated:
            def __init__(self):
                self.live = {number: queued(id=number) for number in range(1000, 1101)}
                self.cancelled = []

            def request(self, method, path, data=None):
                if "status=" in path or "event=" in path:
                    page = int(path.rsplit("page=", 1)[-1])
                    rows = list(self.live.values()) if "status=queued&" in path else []
                    return dict(workflow_runs=rows[(page - 1) * 100:page * 100])
                number = int(path.split("/runs/", 1)[1].split("/", 1)[0])
                if method == "POST":
                    self.cancelled.append(number)
                    del self.live[number]
                    return None
                if "/jobs?" in path:
                    return dict(total_count=0, jobs=[])
                return self.live[number]

        api = Paginated()
        with patch.object(recovery, "inventory", return_value=("main", [])):
            self.assertEqual(self.recover(api, apply=True), [])
        self.assertEqual(api.cancelled, list(range(1000, 1101)))

    def test_needed_build_dispatches_before_obsolete_cleanup_consumes_the_budget(self):
        class Priority(AcquisitionGitHub):
            other = queued(id=20, head_sha="b" * 40, display_title="pr-build pr=2 head=" + "b" * 40)

            def request(self, method, path, data=None):
                if method == "GET" and "status=" in path:
                    return dict(workflow_runs=[self.other, self.live] if "status=queued&" in path else [])
                if method == "GET" and path == "repos/owner/project/actions/runs/20":
                    return self.other
                value = super().request(method, path, data)
                if method == "POST" and path.endswith("/20/cancel"):
                    self.stats = {"read": {"buckets": {"core": {"remaining": "1499"}}}}
                return value

        api = Priority()
        self.assertEqual(len(self.recover(api, apply=True, api_reserve=1500)), 1)
        self.assertEqual([p.rsplit("/", 2)[-2:] for p, _ in api.writes],
                         [["10", "cancel"], ["pr-build.yml", "dispatches"], ["20", "cancel"]])

    def test_fresh_head_run_blocks_dispatch_without_rescanning_global_status_lists(self):
        class Race(GitHub):
            head_reads = 0

            def request(self, method, path, data=None):
                if path == "repos/owner/project/actions/runs/10" and self.head_reads > 1:
                    return queued(status="in_progress")
                if "head_sha=" in path:
                    self.head_reads += 1
                    if self.head_reads > 1:
                        return dict(workflow_runs=[queued(status="in_progress")])
                return super().request(method, path, data)

        api = Race()
        with patch.object(api, "request", wraps=api.request) as calls:
            self.assertEqual(self.recover(api, apply=True), [])
        self.assertEqual(sum("status=" in c.args[1] for c in calls.call_args_list), 5)
        self.assertEqual(api.writes, [])


PUSHED = "2026-10-28T13:00:00Z"  # five hours before NOW


def pull(number=1, *, head=HEAD, state=None, run_id=30, labels=(), pushed=PUSHED):
    contexts = [] if state is None else [
        dict(context="build", state=state, targetUrl=f"https://github.com/owner/project/actions/runs/{run_id}")
    ]
    return dict(
        number=number, headRefOid=head, isDraft=False, updatedAt=pushed, createdAt="2026-10-01T00:00:00Z",
        labels=dict(nodes=[dict(name=name) for name in labels]),
        commits=dict(nodes=[dict(commit=dict(oid=head, committedDate=pushed, status=dict(contexts=contexts)))]),
    )


TIMED_OUT = dict(id=1, run_id=30, run_attempt=1, name="sandboxed-build", status="completed", conclusion="cancelled",
                 runner_name="fleet-pool-runner")


def cancelled(**changes):
    value = queued(
        id=30, status="completed", conclusion="cancelled", run_started_at="2026-10-28T11:00:00Z",
        created_at="2026-10-28T11:00:00Z", updated_at="2026-10-28T17:00:05Z",
    )
    value.update(changes)
    return value


class Interrupted:
    """A repository whose open heads, cancelled runs, live runs and jobs are given directly."""

    def __init__(self, pulls, *, cancelled_runs=(), live=(), jobs=None, current=None):
        self.pulls, self.cancelled_runs, self.live = list(pulls), list(cancelled_runs), list(live)
        self.jobs = jobs or {}
        self.current = current
        self.writes, self.paths = [], []

    def graphql(self, query, variables):
        if query == recovery.CURRENT:
            found = next(p for p in self.pulls if p["number"] == variables["pr"])
            commit = self.current or found["commits"]["nodes"][-1]["commit"]
            return dict(repository=dict(
                pullRequest=dict(state="OPEN", isDraft=False, headRefOid=found["headRefOid"], labels=found["labels"]),
                object=dict(status=commit["status"]),
            ))
        return dict(repository=dict(
            defaultBranchRef=dict(name="main"),
            pullRequests=dict(nodes=self.pulls, pageInfo=dict(hasNextPage=False, endCursor=None)),
        ))

    def request(self, method, path, data=None):
        self.paths.append(path)
        if method == "POST":
            self.writes.append((path, data))
            return None
        if "/jobs?" in path:
            run_id = int(path.split("/runs/", 1)[1].split("/", 1)[0])
            jobs = self.jobs.get(run_id, [])
            return dict(total_count=len(jobs), jobs=jobs)
        if "status=cancelled" in path:
            return dict(total_count=len(self.cancelled_runs), workflow_runs=self.cancelled_runs)
        if "status=" in path:
            state = path.split("status=", 1)[1].split("&", 1)[0]
            return dict(workflow_runs=[r for r in self.live if r["status"] == state])
        if "head_sha=" in path:
            head = path.split("head_sha=", 1)[1].split("&", 1)[0]
            return dict(workflow_runs=[r for r in self.cancelled_runs + self.live if r["head_sha"] == head])
        if "/actions/runs/" in path:
            run_id = int(path.rsplit("/", 1)[1])
            return next(r for r in self.cancelled_runs + self.live if r["id"] == run_id)
        return dict(workflow_runs=[])


def dispatches(api):
    return [data["inputs"]["pr"] for path, data in api.writes if path.endswith("/dispatches")]


class InterruptedBuildTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.report = Path(temporary.name) / "stuck.json"

    def recover(self, api, **kwargs):
        kwargs.setdefault("stuck_report", self.report)
        return recovery.recover(api, "owner/project", now=NOW, cleanup=False, **kwargs)

    def test_without_a_report_to_remember_it_an_interrupted_build_is_not_retried(self):
        api = Interrupted([pull(state="FAILURE")], cancelled_runs=[cancelled()], jobs={30: [TIMED_OUT]})
        self.assertEqual(self.recover(api, apply=True, stuck_report=None), [])
        self.assertEqual(api.writes, [])

    def test_a_rerun_posting_a_new_status_is_classified_afresh(self):
        api = Interrupted([pull(state="FAILURE")], cancelled_runs=[cancelled()], jobs={30: [TIMED_OUT]})
        self.recover(api, apply=True)
        self.assertEqual(json.loads(self.report.read_text())["memory"]["retried"]["1"]["run"], 30)
        rerun = pull(state="FAILURE")
        rerun["commits"]["nodes"][0]["commit"]["status"]["contexts"][0]["createdAt"] = "2026-10-28T17:30:00Z"
        api.pulls, api.cancelled_runs = [rerun], []  # the rerun failed for real
        self.recover(api, apply=True)
        report = json.loads(self.report.read_text())
        self.assertEqual((report["heads"], list(report["memory"]["retried"])), ([], ["1"]))
        self.assertEqual(dispatches(api), ["1"])

    def test_build_cancelled_at_the_job_timeout_is_retried_once_without_waiting_for_grace(self):
        api = Interrupted([pull(state="FAILURE")], cancelled_runs=[cancelled()], jobs={30: [TIMED_OUT]})
        with TemporaryDirectory() as tmp:
            report = Path(tmp) / "stuck.json"
            selected = self.recover(api, apply=True, stuck_report=report)
            self.assertEqual(selected[0]["retry_of_interrupted"], 30)
            self.assertEqual(dispatches(api), ["1"])
            # The retry finished without reporting; it is spent, and the head is reported instead.
            self.assertEqual(self.recover(api, apply=True, stuck_report=report), [])
            self.assertEqual(dispatches(api), ["1"])
            self.assertEqual([h["reason"] for h in json.loads(report.read_text())["heads"]], ["retry-interrupted"])

    def test_six_hour_workflow_without_an_acquired_build_is_not_an_interrupted_build(self):
        api = Interrupted([pull(state="FAILURE")], cancelled_runs=[cancelled()], jobs={30: []})
        self.assertEqual(self.recover(api, apply=True), [])

    def test_build_job_cancelled_short_of_the_timeout_is_retried_but_a_real_failure_is_not(self):
        early = dict(updated_at="2026-10-28T12:00:00Z")
        for job, count in [
            (dict(name="sandboxed-build", status="completed", conclusion="cancelled", runner_id=7), 1),
            (dict(name="sandboxed-build", status="completed", conclusion="failure", runner_id=7), 0),
            (dict(name="sandboxed-build", status="completed", conclusion="cancelled", runner_id=0), 0),
        ]:
            with self.subTest(job=job):
                job = dict(job, id=1, run_id=30, run_attempt=1)
                api = Interrupted([pull(state="FAILURE")], cancelled_runs=[cancelled(**early)], jobs={30: [job]})
                self.assertEqual(len(self.recover(api, apply=True)), count)
        api = Interrupted([pull(state="FAILURE")], cancelled_runs=[])
        self.assertEqual(self.recover(api, apply=True), [])

    def test_interrupted_retry_or_rerun_is_reported_not_retried_again(self):
        for changes in (dict(event="workflow_dispatch", display_title="pr-build pr=1 head=" + HEAD),
                        dict(run_attempt=2)):
            with self.subTest(changes=changes), patch("sys.stdout") as out:
                api = Interrupted([pull(state="FAILURE")], cancelled_runs=[cancelled(**changes)],
                                  jobs={30: [dict(TIMED_OUT, run_attempt=changes.get("run_attempt", 1))]})
                with TemporaryDirectory() as tmp:
                    report = Path(tmp) / "stuck.json"
                    self.assertEqual(self.recover(api, apply=True, stuck_report=report), [])
                    heads = json.loads(report.read_text())["heads"]
                self.assertEqual([(h["pr"], h["reason"], h["run"]) for h in heads], [(1, "retry-interrupted", 30)])
                self.assertEqual(api.writes, [])
                self.assertIn('"stuck_head": 1', "".join(str(c.args[0]) for c in out.write.call_args_list))

    def test_reported_interrupted_retry_stays_reported_after_it_leaves_the_listing_window(self):
        api = Interrupted([pull(state="FAILURE")], cancelled_runs=[cancelled(run_attempt=2)],
                          jobs={30: [dict(TIMED_OUT, run_attempt=2)]})
        with TemporaryDirectory() as tmp:
            report = Path(tmp) / "stuck.json"
            self.recover(api, stuck_report=report)
            api.cancelled_runs = []
            api.pulls = [pull(state="FAILURE", labels=["hold"])]  # a temporary hold keeps the memory
            self.recover(api, stuck_report=report)
            self.assertEqual(json.loads(report.read_text())["heads"], [])
            api.pulls = [pull(state="FAILURE")]
            self.recover(api, stuck_report=report)
            self.assertEqual([h["reason"] for h in json.loads(report.read_text())["heads"]], ["retry-interrupted"])
            api.pulls = [pull(state="FAILURE", run_id=31)]  # a later build's real failure
            self.recover(api, stuck_report=report)
            self.assertEqual(json.loads(report.read_text())["heads"], [])
        self.assertEqual(api.writes, [])

    def test_unwritable_report_skips_the_retry_but_not_other_recovery(self):
        missing = pull(2, head="b" * 40, pushed="2026-10-21T05:00:00Z")
        api = Interrupted([pull(state="FAILURE"), missing], cancelled_runs=[cancelled()], jobs={30: [TIMED_OUT]})
        blocker = self.report.parent / "file"
        blocker.write_text("")
        self.recover(api, apply=True, stuck_report=blocker / "stuck.json")
        self.assertEqual(dispatches(api), ["2"])

    def test_pass_budget_stops_the_cancelled_run_listing(self):
        api = Interrupted([pull(state="FAILURE")], cancelled_runs=[cancelled()], jobs={30: [TIMED_OUT]})
        api.stats = {"read": {"requests": 1500}}
        with TemporaryDirectory() as tmp:
            report = Path(tmp) / "stuck.json"
            self.assertEqual(self.recover(api, apply=True, api_budget=1500, stuck_report=report), [])
            self.assertFalse(json.loads(report.read_text())["complete"])
        self.assertFalse(any("/jobs?" in path for path in api.paths))

    def test_status_change_before_dispatch_cancels_the_retry(self):
        moved = pull(state="SUCCESS", run_id=31)["commits"]["nodes"][0]["commit"]
        api = Interrupted([pull(state="FAILURE")], cancelled_runs=[cancelled()], current=moved,
                          jobs={30: [TIMED_OUT]})
        self.assertEqual(self.recover(api, apply=True), [])
        self.assertEqual(api.writes, [])

    def test_self_tested_heads_are_neither_retried_nor_reported(self):
        api = Interrupted([pull(state="FAILURE", labels=["self-tested"]), pull(2, head="b" * 40, labels=["self-tested"])],
                          cancelled_runs=[cancelled()], jobs={30: [TIMED_OUT]})
        with TemporaryDirectory() as tmp:
            report = Path(tmp) / "stuck.json"
            self.assertEqual(self.recover(api, apply=True, stuck_report=report), [])
            self.assertEqual(json.loads(report.read_text())["heads"], [])


class OldCutOffBuildTests(unittest.TestCase):
    """A build cut off before the listing window (a label event's skip dispatch cancels it) is read directly."""

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.report = Path(temporary.name) / "stuck.json"

    def recover(self, api, **kwargs):
        return recovery.recover(api, "owner/project", now=NOW, cleanup=False, stuck_report=self.report, **kwargs)

    @staticmethod
    def head(description=recovery.CUT_OFF_DESCRIPTION):
        item = pull(state="FAILURE")
        item["commits"]["nodes"][0]["commit"]["status"]["contexts"][0]["description"] = description
        return item

    def test_an_old_cut_off_build_outside_the_listing_is_retried_once(self):
        old = cancelled(created_at="2026-10-20T11:00:00Z", run_started_at="2026-10-20T11:00:00Z")
        api = Interrupted([self.head()], jobs={30: [TIMED_OUT]})
        api.request = lambda method, path, data=None, original=api.request: (
            old if path == "repos/owner/project/actions/runs/30" else original(method, path, data))
        selected = self.recover(api, apply=True)
        self.assertEqual([s["retry_of_interrupted"] for s in selected], [30])
        self.assertEqual(dispatches(api), ["1"])
        self.assertEqual(self.recover(api, apply=True), [])  # the retry is spent
        self.assertEqual(dispatches(api), ["1"])

    def test_an_old_build_cancelled_while_it_ran_is_retried_once(self):
        old = cancelled(created_at="2026-10-20T11:00:00Z", run_started_at="2026-10-20T11:00:00Z")
        api = Interrupted([self.head(recovery.self_tested_route.CANCELLED_DESCRIPTION)], jobs={30: [TIMED_OUT]})
        api.request = lambda method, path, data=None, original=api.request: (
            old if path == "repos/owner/project/actions/runs/30" else original(method, path, data))
        self.assertEqual([s["retry_of_interrupted"] for s in self.recover(api, apply=True)], [30])
        self.assertEqual(self.recover(api, apply=True), [])  # the retry is spent
        self.assertEqual(dispatches(api), ["1"])

    def test_an_old_real_failure_costs_no_run_read(self):
        api = Interrupted([self.head("sandboxed build, audit, or simp-NF lint failed")], jobs={30: [TIMED_OUT]})
        self.assertEqual(self.recover(api, apply=True), [])
        self.assertFalse(any(path.endswith("/actions/runs/30") for path in api.paths))

    def old_api(self, **changes):
        old = cancelled(created_at="2026-10-20T11:00:00Z", run_started_at="2026-10-20T11:00:00Z", **changes)
        api = Interrupted([self.head()], jobs={30: [dict(TIMED_OUT, run_attempt=changes.get("run_attempt", 1))]})
        original = api.request

        def request(method, path, data=None):
            if path == "repos/owner/project/actions/runs/30":
                api.paths.append(path)
                return old
            return original(method, path, data)

        api.request = request
        return api

    def test_an_old_dispatched_or_rerun_cut_off_build_is_reported_not_retried(self):
        for changes in (dict(event="workflow_dispatch"), dict(run_attempt=2), dict(id=31)):
            with self.subTest(changes=changes):
                api = self.old_api(**changes)
                self.assertEqual(self.recover(api, apply=True), [])
                self.assertEqual(api.writes, [])

    def test_the_run_read_spending_the_budget_leaves_the_jobs_read_for_the_next_pass(self):
        api = self.old_api()
        calls = []
        def reserved(*args):
            calls.append(1)
            return bool(api.paths) and api.paths[-1] == "repos/owner/project/actions/runs/30"
        with patch.object(recovery, "quota_reserved", side_effect=reserved):
            retry, exhausted, complete = recovery.interrupted_heads(api, "owner/project", api.pulls, NOW, {})
        self.assertEqual((retry, exhausted, complete), ([], {}, False))
        self.assertFalse(any("/jobs?" in path for path in api.paths))

    def test_an_old_cut_off_run_that_never_acquired_a_build_is_not_retried(self):
        old = cancelled(created_at="2026-10-20T11:00:00Z")
        api = Interrupted([self.head()], jobs={30: []})
        api.request = lambda method, path, data=None, original=api.request: (
            old if path == "repos/owner/project/actions/runs/30" else original(method, path, data))
        self.assertEqual(self.recover(api, apply=True), [])


class ThreadExhaustionTests(unittest.TestCase):
    """A build that failed only because the CI host ran out of threads is retried once."""

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.report = Path(temporary.name) / "stuck.json"

    def recover(self, api, **kwargs):
        return recovery.recover(api, "owner/project", now=NOW, cleanup=False, stuck_report=self.report, **kwargs)

    def api(self, description=recovery.THREADS_DESCRIPTION, labels=(), **changes):
        item = pull(state="FAILURE", labels=labels)
        item["commits"]["nodes"][0]["commit"]["status"]["contexts"][0]["description"] = description
        run = cancelled(**{"conclusion": "failure", **changes})
        api = Interrupted([item])
        original = api.request

        def request(method, path, data=None):
            if path == "repos/owner/project/actions/runs/30":
                api.paths.append(path)
                return run
            return original(method, path, data)

        api.request = request
        return api

    def test_the_description_is_pr_ci_word_for_word(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/pr-build.yml").read_text()
        self.assertIn(f'state=failure; desc="{recovery.THREADS_DESCRIPTION}"', workflow)

    def test_a_thread_exhaustion_failure_is_retried_once_without_a_jobs_read(self):
        api = self.api()
        selected = self.recover(api, apply=True)
        self.assertEqual([s["retry_of_interrupted"] for s in selected], [30])
        self.assertEqual(dispatches(api), ["1"])
        self.assertFalse(any("/jobs?" in path for path in api.paths))
        self.assertEqual(self.recover(api, apply=True), [])  # the retry is spent
        self.assertEqual(dispatches(api), ["1"])
        self.assertEqual([h["reason"] for h in json.loads(self.report.read_text())["heads"]], ["retry-interrupted"])

    def test_the_retry_is_spent_for_the_head_whatever_fails_on_it_next(self):
        api = self.api()
        self.recover(api, apply=True)
        self.assertEqual(dispatches(api), ["1"])
        # The retry passed, then a reopen's new original build ran out of threads on the same head.
        passed = pull(state="SUCCESS", run_id=31)
        api.pulls = [passed]
        self.recover(api, apply=True)
        again = self.api(id=32)
        again.pulls[0]["commits"]["nodes"][0]["commit"]["status"]["contexts"][0].update(
            targetUrl="https://github.com/owner/project/actions/runs/32", createdAt="2026-10-28T17:40:00Z")
        original = again.request
        again.request = lambda method, path, data=None: original(
            method, path.replace("/runs/32", "/runs/30") if path.endswith("/runs/32") else path, data)
        self.assertEqual(recovery.recover(again, "owner/project", now=NOW, cleanup=False, stuck_report=self.report,
                                          apply=True), [])
        self.assertEqual(again.writes, [])
        # A new head is owed its own retry.
        moved = self.api()
        moved.pulls[0]["headRefOid"] = "b" * 40
        moved.pulls[0]["commits"]["nodes"][0]["commit"]["oid"] = "b" * 40
        self.assertEqual(len(recovery.recover(moved, "owner/project", now=NOW, cleanup=False,
                                              stuck_report=self.report, apply=True)), 1)

    def test_a_hosted_timeout_is_retried_once_like_a_thread_failure(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/pr-build.yml").read_text()
        self.assertIn(f'state=failure; desc="{recovery.HOSTED_TIMEOUT_DESCRIPTION}"', workflow)
        api = self.api(description=recovery.HOSTED_TIMEOUT_DESCRIPTION)
        selected = self.recover(api, apply=True)
        self.assertEqual([s["retry_of_interrupted"] for s in selected], [30])
        self.assertEqual(dispatches(api), ["1"])
        self.assertFalse(any("/jobs?" in path for path in api.paths))
        self.assertEqual(self.recover(api, apply=True), [])  # the retry is spent
        self.assertEqual(dispatches(api), ["1"])

    def test_a_runner_setup_failure_is_retried_once_like_a_thread_failure(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/pr-build.yml").read_text()
        self.assertIn(f'state=failure; desc="{recovery.SETUP_DESCRIPTION}"', workflow)
        api = self.api(description=recovery.SETUP_DESCRIPTION)
        selected = self.recover(api, apply=True)
        self.assertEqual([s["retry_of_interrupted"] for s in selected], [30])
        self.assertEqual(dispatches(api), ["1"])
        self.assertEqual(self.recover(api, apply=True), [])  # the retry is spent
        self.assertEqual(dispatches(api), ["1"])

    def test_a_failed_candidate_checkout_on_a_dispatched_build_is_retried_once(self):
        # A local checkout of the candidate head ran past its deadline on recovery's own replacement
        # dispatch: the report names it a runner setup failure, owed one retry, and no more.
        api = self.api(description=recovery.SETUP_DESCRIPTION, event="workflow_dispatch")
        selected = self.recover(api, apply=True)
        self.assertEqual([s["retry_of_interrupted"] for s in selected], [30])
        self.assertEqual(dispatches(api), ["1"])
        self.assertEqual(self.recover(api, apply=True), [])  # the retry is spent
        self.assertEqual(dispatches(api), ["1"])
        self.assertEqual([h["reason"] for h in json.loads(self.report.read_text())["heads"]], ["retry-interrupted"])
        # The retry, a dispatch too, posts its own checkout failure on the same head: not retried again.
        again = self.api(description=recovery.SETUP_DESCRIPTION, event="workflow_dispatch", id=31)
        again.pulls[0]["commits"]["nodes"][0]["commit"]["status"]["contexts"][0].update(
            targetUrl="https://github.com/owner/project/actions/runs/31", createdAt="2026-10-28T17:40:00Z")
        original = again.request
        again.request = lambda method, path, data=None: original(
            method, path.replace("/runs/31", "/runs/30") if path.endswith("/runs/31") else path, data)
        self.assertEqual(self.recover(again, apply=True), [])
        self.assertEqual(again.writes, [])

    def test_a_git_fetch_failure_is_retried_once_like_a_thread_failure(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/pr-build.yml").read_text()
        self.assertIn(f'state=failure; desc="{recovery.GIT_FETCH_DESCRIPTION}"', workflow)
        api = self.api(description=recovery.GIT_FETCH_DESCRIPTION)
        selected = self.recover(api, apply=True)
        self.assertEqual([s["retry_of_interrupted"] for s in selected], [30])
        self.assertEqual(dispatches(api), ["1"])
        self.assertEqual(self.recover(api, apply=True), [])  # the retry is spent
        self.assertEqual(dispatches(api), ["1"])

    def test_an_ordinary_failure_is_not_retried(self):
        api = self.api(description="sandboxed build, audit, or simp-NF lint failed")
        self.assertEqual(self.recover(api, apply=True), [])
        self.assertEqual(dispatches(api), [])

    def test_a_later_cancellation_on_the_head_keeps_the_retry_spent(self):
        threads = self.api().pulls[0]
        cancelled_head = pull(state="FAILURE", run_id=33)
        for kind in ("retried", "exhausted"):
            with self.subTest(kind=kind):
                previous = {"memory": {kind: {"1": dict(head=HEAD, run=30, posted=None, seen=NOW, threads=True)}}}
                # A cancelled build's retry (or a cancelled rerun found exhausted) replaces the entry.
                if kind == "retried":
                    memory = recovery.remember(previous, [cancelled_head], {}, [(1, cancelled_head)], NOW)
                else:
                    memory = recovery.remember(previous, [cancelled_head], {1: 33}, [], NOW)
                self.assertTrue(memory[kind]["1"]["threads"])
                retry, exhausted, _ = recovery.interrupted_heads(Interrupted([threads]), "owner/project",
                                                                 [threads], NOW, memory)
                self.assertEqual((retry, exhausted), ([], {1: 30}))

    def test_a_dispatch_recovery_did_not_record_is_owed_its_retry(self):
        # Recovery's replacement for a build cancelled before it got a runner is a dispatch, but not
        # the head's retry; neither is a label rebuild or a manual run.
        api = self.api(event="workflow_dispatch")
        self.assertEqual([s["retry_of_interrupted"] for s in self.recover(api, apply=True)], [30])
        self.assertEqual(dispatches(api), ["1"])
        self.assertEqual(self.recover(api, apply=True), [])  # the retry is spent
        self.assertEqual(dispatches(api), ["1"])
        self.assertEqual([h["reason"] for h in json.loads(self.report.read_text())["heads"]], ["retry-interrupted"])
        # The retry is a dispatch too; when it fails on infrastructure, the memory says it was the retry.
        again = self.api(event="workflow_dispatch", id=31)
        again.pulls[0]["commits"]["nodes"][0]["commit"]["status"]["contexts"][0].update(
            targetUrl="https://github.com/owner/project/actions/runs/31", createdAt="2026-10-28T17:40:00Z")
        original = again.request
        again.request = lambda method, path, data=None: original(
            method, path.replace("/runs/31", "/runs/30") if path.endswith("/runs/31") else path, data)
        self.assertEqual(self.recover(again, apply=True), [])
        self.assertEqual(again.writes, [])

    def test_a_cut_off_builds_retry_that_fails_on_infrastructure_is_not_retried_again(self):
        # Recovery retried the head's cut-off build; that retry, a dispatch, then hit the hosted limit.
        previous = dict(schema=recovery.STUCK_SCHEMA, repo="owner/project", heads=[],
                        memory=dict(retried={"1": dict(head=HEAD, run=29, posted=None, seen=NOW)}, exhausted={}))
        self.report.write_text(json.dumps(previous))
        api = self.api(description=recovery.HOSTED_TIMEOUT_DESCRIPTION, event="workflow_dispatch")
        self.assertEqual(self.recover(api, apply=True), [])
        self.assertEqual(api.writes, [])

    def test_a_retry_that_runs_out_of_threads_too_is_reported_not_retried(self):
        for changes in (dict(run_attempt=2),):
            with self.subTest(changes=changes):
                api = self.api(**changes)
                self.assertEqual(self.recover(api, apply=True), [])
                self.assertEqual(api.writes, [])
        # Spent on that head even after a later build passes and another runs out of threads.
        api.pulls = [pull(state="SUCCESS", run_id=31)]
        self.recover(api, apply=True)
        again = self.api(id=32)
        again.pulls[0]["commits"]["nodes"][0]["commit"]["status"]["contexts"][0].update(
            targetUrl="https://github.com/owner/project/actions/runs/32", createdAt="2026-10-28T17:40:00Z")
        original = again.request
        again.request = lambda method, path, data=None: original(
            method, path.replace("/runs/32", "/runs/30") if path.endswith("/runs/32") else path, data)
        self.assertEqual(self.recover(again, apply=True), [])
        self.assertEqual(again.writes, [])

    def test_only_a_completed_failed_ordinary_build_qualifies(self):
        for changes in (dict(conclusion="cancelled"), dict(status="in_progress", conclusion=None), dict(id=31)):
            with self.subTest(changes=changes):
                api = self.api(**changes)
                self.assertEqual(self.recover(api, apply=True), [])
                self.assertEqual(api.writes, [])

    def test_other_failures_and_self_tested_heads_cost_no_run_read(self):
        for kwargs in (dict(description="sandboxed build, audit, or simp-NF lint failed"),
                       dict(labels=["self-tested"])):
            with self.subTest(**kwargs):
                api = self.api(**kwargs)
                self.assertEqual(self.recover(api, apply=True), [])
                self.assertFalse(any(path.endswith("/actions/runs/30") for path in api.paths))
                self.assertEqual(api.writes, [])


class StuckHeadTests(unittest.TestCase):
    def stuck(self, pulls, live=()):
        return recovery.stuck_heads(pulls, list(live), {}, NOW)

    def test_head_without_ci_three_hours_after_its_push_is_stuck(self):
        heads = self.stuck([pull()])
        self.assertEqual([(h["pr"], h["reason"], h["last_push_at"]) for h in heads],
                         [(1, "no-ci", recovery.timestamp(PUSHED))])
        self.assertEqual(self.stuck([pull(pushed="2026-10-28T16:00:00Z")]), [])
        self.assertEqual(self.stuck([pull(state="FAILURE"), pull(2, state="SUCCESS")]), [])
        self.assertEqual(len(self.stuck([pull(state="PENDING")])), 1)  # a dead pending status is not CI

    def test_live_run_final_label_or_self_test_is_not_stuck(self):
        live = queued(status="in_progress", run_attempt=1)
        self.assertEqual(self.stuck([pull()], live=[live]), [])
        for label in ("awaiting-author", "needs-human-review", "merge-conflict", "hold", "wip", "keep", "on-hold",
                      "self-tested"):
            with self.subTest(label=label):
                self.assertEqual(self.stuck([pull(labels=[label])]), [])
        self.assertEqual(len(self.stuck([pull(labels=["ci-failed"])])), 1)

    def test_memory_outlives_a_draft_round_trip_but_not_a_new_verdict_or_two_weeks(self):
        head = pull(state="FAILURE")
        entry = dict(recovery.verdict(head), seen=NOW)
        previous = dict(memory=dict(retried={"1": entry}, exhausted={}))
        self.assertEqual(recovery.remember(previous, [], {}, [], NOW + 86400)["retried"], {"1": entry})
        self.assertEqual(recovery.remember(previous, [], {}, [], NOW + 15 * 86400)["retried"], {})
        # A retry is kept for as long as its head is current, whatever the verdict; a new head drops it.
        later = pull(state="FAILURE", run_id=31)
        self.assertEqual(recovery.remember(previous, [later], {}, [], NOW)["retried"], {"1": entry})
        moved = pull(state="FAILURE", head="b" * 40, run_id=31)
        self.assertEqual(recovery.remember(previous, [moved], {}, [], NOW)["retried"], {})

    def test_report_keeps_the_start_of_a_continuing_stuck_period(self):
        heads = self.stuck([pull()])
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "state" / "stuck.json"
            first = recovery.write_stuck_report(path, "owner/project", heads, NOW, True)
            self.assertEqual(first["memory"], {})
            self.assertEqual(first["stuck_since"], NOW)
            later = recovery.write_stuck_report(path, "owner/project", heads, NOW + 3600, True)
            self.assertEqual(later["stuck_since"], NOW)
            self.assertEqual(json.loads(path.read_text())["observed_at"], NOW + 3600)
            gap = recovery.write_stuck_report(path, "owner/project", heads, NOW + 5 * 3600, True)
            self.assertEqual(gap["stuck_since"], NOW + 5 * 3600)
            clear = recovery.write_stuck_report(path, "owner/project", [], NOW + 6 * 3600, False)
            self.assertEqual((clear["stuck_since"], clear["complete"]), (None, False))
            again = recovery.write_stuck_report(path, "owner/project", heads, NOW + 7 * 3600, True)
            self.assertEqual(again["stuck_since"], NOW + 7 * 3600)



class AnyAuthorSelfTestTests(unittest.TestCase):
    """Readiness and admission honour the label from any author, so it always keeps its route here."""

    def test_any_authors_labelled_head_is_neither_built_retried_nor_stuck(self):
        old = "2026-10-21T05:00:00Z"
        api = Interrupted([pull(labels=["self-tested"], pushed=old)])
        with TemporaryDirectory() as tmp:
            recovery.recover(api, "owner/project", now=NOW, cleanup=False, apply=True,
                             stuck_report=Path(tmp) / "stuck.json")
        self.assertEqual(api.writes, [])
        api = Interrupted([pull(state="FAILURE", labels=["self-tested"])], cancelled_runs=[cancelled()],
                          jobs={30: [TIMED_OUT]})
        with TemporaryDirectory() as tmp:
            recovery.recover(api, "owner/project", now=NOW, cleanup=False, apply=True,
                             stuck_report=Path(tmp) / "stuck.json")
        self.assertEqual(api.writes, [])
        self.assertEqual(recovery.stuck_heads([pull(labels=["self-tested"])], [], {}, NOW), [])
        for excluded in ("full-lint", "lint-repair"):
            with self.subTest(excluded=excluded):
                self.assertFalse(recovery.self_tested(pull(labels=["self-tested", excluded])))


if __name__ == "__main__":
    unittest.main()
