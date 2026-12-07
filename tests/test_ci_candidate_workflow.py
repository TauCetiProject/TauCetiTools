import contextlib
import copy
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from dataclasses import replace
from functools import partial
from pathlib import Path
from unittest.mock import patch

import yaml

from tauceti_tools import ci_candidate as cc
from tauceti_tools import ci_candidate_workflow as cw
from tauceti_tools.assets.scripts import github_api
from tauceti_tools.ci_candidate_evidence import EvidenceUnavailable, GitHubEvidence
from tauceti_tools.forge import GITHUB
from tauceti_tools.project import ConfigError, parse
from tauceti_tools.upstreams import ResolutionUnavailable
from tests import test_ci_candidate as fixtures

context, policy, request, run = fixtures.context, fixtures.policy, fixtures.request, fixtures.run

CONFIG = b"""schema_version=2
[project]
branch="pilot"
[forges.native]
kind="forgejo"
url="https://source.example"
[repositories]
content={forge="native",name="team/Math"}
roadmap={forge="native",name="team/Roadmap"}
[lean]
roots=["Math"]
[ci]
backend="github-actions"
repository="team/Execution"
[[upstreams]]
package="mathlib"
repo="leanprover-community/mathlib4"
branch="master"
"""


class Workflow(unittest.TestCase):
    def setUp(self):
        # All incomplete-evidence waits in these tests advance a bounded fake
        # clock; a missing field must not turn a regression into a wall-time wait.
        self.elapsed = 0
        original_publication = cw.publication_verdict
        publication_patch = patch.object(
            cw, "publication_verdict", partial(original_publication, clock=lambda: self.elapsed, sleep=self.advance)
        )
        publication_patch.start()
        self.addCleanup(publication_patch.stop)
        self.policy = cc.ExecutionPolicy.parse(policy().record(with_config=False), configuration=CONFIG)
        self.request = request(self.policy)
        self.context = context(self.request, self.policy)
        self.evidence = {
            "tested_commit": self.request.head,
            "tested_tree": self.request.tree,
            "build_state": "success",
            "scope": "success",
            "bump_guard": "success",
            "publication_staged": "true",
            "scope_complete": "1",
            "scope_rejected": "",
            "pins_known": "1",
            "bump_complete": "1",
            "size_complete": "1",
            "infrastructure": "",
            "build_outcome": "success",
            "source_check": "success",
            "job_result": "success",
        }

    def test_dedicated_trusted_source_configuration_keeps_default_project_separate(self):
        with tempfile.TemporaryDirectory() as directory:
            gate = Path(directory)
            default = gate / "tauceti.toml"
            default.write_bytes(b"ordinary GitHub project configuration")
            self.assertEqual(cw.source_configuration_path(default), default)
            dedicated = gate / ".tauceti" / "ci-source.toml"
            dedicated.parent.mkdir()
            dedicated.write_bytes(CONFIG)
            self.assertEqual(cw.source_configuration_path(default), dedicated)
            explicit = gate / "operator-config.toml"
            self.assertEqual(cw.source_configuration_path(explicit), explicit)

    def advance(self, seconds):
        self.elapsed += seconds

    def test_source_build_bootstrap_uses_qualified_settings_without_enabling_legacy_consumers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            conf = root / "tauceti.toml"
            conf.write_bytes(CONFIG)
            env = cw.bootstrap(self.request, self.policy, self.context, conf, root / "scripts")
            self.assertEqual(json.loads(env["TAUCETI_SOURCE_REPOSITORY"]), self.policy.source.record())
            self.assertEqual(json.loads(env["TAUCETI_CI_EXECUTION_REPOSITORY"]), self.policy.execution.record())
            self.assertNotIn("TAUCETI_REPO", env)
            self.assertEqual(env["TAUCETI_GITHUB_STATE_URL"], "")
            self.assertEqual(env["TAUCETI_BORS_URL"], "")
            self.assertEqual(env["TAUCETI_LEAN_ROOT"], "Math")
            self.assertEqual(env["TAUCETI_CACHE_REPOSITORY"], "team/Execution")
            self.assertIn('--repo "${TAUCETI_CACHE_REPOSITORY:-', (root / "scripts/lake-cache-get.sh").read_text())
            (root / "bin").mkdir()
            fake_lake = root / "bin/lake"
            fake_lake.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$@" > "$CAPTURE_CACHE_ARGS"\n')
            fake_lake.chmod(0o755)
            (root / "candidate").mkdir()
            cache_env = dict(
                os.environ,
                **env,
                PATH=str(root / "bin") + os.pathsep + os.environ["PATH"],
                RUNNER_TEMP=str(root),
                CAPTURE_CACHE_ARGS=str(root / "cache-args"),
            )
            child = subprocess.run(
                ["bash", str(root / "scripts/lake-cache-get.sh"), str(root / "candidate")],
                env=cache_env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
            arguments = (root / "cache-args").read_text().splitlines()
            self.assertEqual(arguments[arguments.index("--repo") + 1], self.policy.execution.repository.name)
            child = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "from tauceti_tools.assets.scripts.lake_cache_probe import DEFAULT_REPOSITORY; print(DEFAULT_REPOSITORY)",
                ],
                env=cache_env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(child.returncode, 0, child.stderr)
            self.assertEqual(child.stdout.strip(), self.policy.execution.repository.name)
            self.assertIn('module_re="^Math(', (root / "scripts/lint-scope.sh").read_text())
            project = parse(CONFIG)
            self.assertEqual(project.roots, ["Math"])
            self.assertEqual(project.roadmap_dir, "Roadmap")
            self.assertEqual(project.github_upstreams[0]["repo"], "leanprover-community/mathlib4")
            with self.assertRaisesRegex(ConfigError, "GitHub-only"):
                project.environment()

    def test_bootstrap_rejects_project_source_or_execution_mismatch(self):
        for old, new in ((b"team/Math", b"other/Math"), (b"team/Execution", b"other/Execution")):
            with self.subTest(old=old), tempfile.TemporaryDirectory() as directory:
                conf = Path(directory) / "tauceti.toml"
                conf.write_bytes(CONFIG.replace(old, new))
                with self.assertRaises(ValueError):
                    cw.bootstrap(self.request, self.policy, self.context, conf, Path(directory) / "scripts")

    def publisher_reader(self, *, publisher_changes=None, builder_changes=None, run_changes=None, jobs_changes=None):
        metadata = run(self.request, self.policy)
        metadata.update(status="in_progress", conclusion=None, run_started_at="2026-11-07T20:37:33Z")
        metadata.update(run_changes or {})
        publisher = {
            "name": "validate / publish-merge-group-cache / publish",
            "status": "completed",
            "conclusion": "success",
            "runner_id": 9002,
            "runner_group_id": 0,
            "runner_group_name": "GitHub Actions",
            "labels": ["ubuntu-24.04"],
            "started_at": "2026-11-07T20:40:00Z",
            "completed_at": "2026-11-07T20:41:00Z",
            "steps": [
                {
                    "name": "Confirm the exact revision map on the public endpoint",
                    "status": "completed",
                    "conclusion": "success",
                    "started_at": "2026-11-07T20:40:30Z",
                    "completed_at": "2026-11-07T20:40:40Z",
                }
            ],
        }
        publisher.update(publisher_changes or {})
        builder = {
            "name": "validate / sandboxed-build",
            "runner_id": 9001,
            "status": "completed",
            "conclusion": "success",
            "started_at": "2026-11-07T20:37:40Z",
            "completed_at": "2026-11-07T20:39:50Z",
        }
        builder.update(builder_changes or {})
        jobs = {"total_count": 2, "jobs": [builder, publisher]}
        jobs.update(jobs_changes or {})

        class Reader:
            def get(self, path):
                return copy.deepcopy(jobs if path.endswith("jobs?per_page=100") else metadata)

        return Reader()

    def test_finalizer_requires_the_actual_isolated_publisher_confirmation(self):
        result = cw.finalize(self.request, self.policy, self.context, self.evidence, reader=self.publisher_reader())
        self.assertEqual(result["verdicts"], dict.fromkeys(cc.VERDICTS, "success"))
        for changes in (
            {"runner_id": 9001},
            {"runner_group_id": 1},
            {"labels": ["self-hosted"]},
            {"steps": []},
            {"conclusion": "failure"},
            {"runner_id": 0},
        ):
            with self.subTest(changes=changes):
                result = cw.finalize(
                    self.request,
                    self.policy,
                    self.context,
                    self.evidence,
                    reader=self.publisher_reader(publisher_changes=changes),
                )
                self.assertEqual(result["verdicts"]["publication"], "infrastructure")

    def test_finalizer_publishes_bound_candidate_verdicts_and_not_execution_main(self):
        from unittest.mock import Mock

        result = cw.finalize(self.request, self.policy, self.context, self.evidence, reader=self.publisher_reader())
        writer = Mock()
        cw.publish_statuses(self.request, self.policy, self.context, result, writer=writer)
        calls = writer.request.call_args_list
        self.assertEqual(len(calls), 2)
        for call, name in zip(calls, ("build", "bump-guard"), strict=True):
            self.assertEqual(call.args[:2], ("POST", f"repos/team/Execution/statuses/{self.request.head}"))
            self.assertEqual(call.args[2]["context"], name)
            self.assertEqual(call.args[2]["state"], "success")
            self.assertEqual(call.args[2]["target_url"], f"https://github.com/team/Execution/actions/runs/{self.context['run_id']}")
        altered = copy.deepcopy(result)
        altered["producer"]["attempt"] += 1
        with self.assertRaises(ValueError):
            cw.publish_statuses(self.request, self.policy, self.context, altered, writer=writer)
        self.assertEqual(writer.request.call_count, 2)

    def test_missing_publication_cannot_post_a_passing_build(self):
        from unittest.mock import Mock

        result = cw.finalize(self.request, self.policy, self.context, dict(self.evidence, publication_staged="false"))
        writer = Mock()
        cw.publish_statuses(self.request, self.policy, self.context, result, writer=writer)
        self.assertEqual(writer.request.call_args_list[0].args[2]["state"], "error")

    def test_status_api_failure_retains_a_verified_retryable_result(self):
        from unittest.mock import Mock

        writer = Mock()
        writer.request.side_effect = github_api.APIError("POST", "statuses", 503, {})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            evidence, output = root / "evidence.json", root / "result.json"
            evidence.write_text(json.dumps(self.evidence))
            with (
                patch.dict(os.environ, {"TAUCETI_GITHUB_WRITE_ROLE": "ci-status-app"}),
                patch.object(cw, "context_from_environment", return_value=self.context),
                patch.object(cw, "load_request", return_value=(self.request, self.policy)),
                patch.object(cw, "GitHubEvidence", return_value=self.publisher_reader()),
                patch.object(cw, "GitHub", return_value=writer),
            ):
                code = cw.main(["finalize", "--policy", "trusted.json", "--configuration", "trusted.toml",
                                "--evidence", str(evidence), "--output", str(output), "--publish-statuses"])
            self.assertEqual(code, 1)
            result = json.loads(output.read_text())
            self.assertEqual(result["verdicts"]["publication"], "infrastructure")
            metadata = dict(run(self.request, self.policy), conclusion="failure")
            verified = cc.verify_result(self.request, self.policy, result, metadata,
                                        run_id=self.context["run_id"], attempt=self.context["attempt"])
            self.assertEqual(cc.classify_verdicts(verified), "infrastructure")

    def test_finalizer_verifies_explicit_trusted_publisher_group_and_labels(self):
        selector = dict(group="TauCetiQueueControl", labels=["self-hosted", "linux", "x64",
                        "tauceti-fleet-queue-control", "fleet-" + "a" * 32])
        context = dict(self.context, publisher_runner=selector)
        changes = dict(runner_group_id=6, runner_group_name=selector["group"].lower(), labels=selector["labels"])
        result = cw.finalize(self.request, self.policy, context, self.evidence,
                             reader=self.publisher_reader(publisher_changes=changes))
        self.assertEqual(result["verdicts"]["publication"], "success")
        for invalid in (
            dict(changes, runner_group_name="TauCetiFleet"),
            dict(changes, runner_group_id=0),
            dict(changes, runner_id=9001),
            dict(changes, labels=["self-hosted", "tauceti-fleet-pr"]),
            dict(changes, labels=selector["labels"][:-1] + ["fleet-" + "b" * 32]),
            dict(changes, labels=[None]),
            dict(changes, steps=[]),
        ):
            with self.subTest(invalid=invalid):
                result = cw.finalize(self.request, self.policy, context, self.evidence,
                                     reader=self.publisher_reader(publisher_changes=invalid))
                self.assertEqual(result["verdicts"]["publication"], "infrastructure")
        # Self-hosted publication is never an implicit fallback for the hosted default.
        result = cw.finalize(self.request, self.policy, self.context, self.evidence,
                             reader=self.publisher_reader(publisher_changes=changes))
        self.assertEqual(result["verdicts"]["publication"], "infrastructure")

    def test_publication_cannot_reuse_an_older_attempt_or_partial_jobs_response(self):
        for reader in (
            self.publisher_reader(run_changes={"run_attempt": 3}),
            self.publisher_reader(jobs_changes={"total_count": 3}),
        ):
            result = cw.finalize(self.request, self.policy, self.context, self.evidence, reader=reader)
            self.assertEqual(result["verdicts"]["publication"], "infrastructure")

    def test_publication_rejects_relabelled_jobs_with_old_execution_timestamps(self):
        # The live partial-rerun rehearsal returned new IDs/run_attempt=2 for
        # reused jobs whose steps and execution timestamps still came from 1.
        for builder_changes, publisher_changes in (
            (
                {"id": 128521820800, "run_attempt": 2, "started_at": "2026-11-07T20:28:34Z"},
                {},
            ),
            ({}, {"id": 128521820801, "run_attempt": 2, "started_at": "2026-11-07T20:33:00Z"}),
            ({"started_at": "2026-11-07T20:37:33Z"}, {}),
        ):
            with self.subTest(builder=builder_changes, publisher=publisher_changes):
                result = cw.finalize(
                    self.request,
                    self.policy,
                    self.context,
                    self.evidence,
                    reader=self.publisher_reader(builder_changes=builder_changes, publisher_changes=publisher_changes),
                )
                self.assertEqual(result["verdicts"]["publication"], "infrastructure")

    def test_reused_build_job_is_rejected_at_once_even_with_incomplete_publisher_steps(self):
        for publisher_changes in ({}, {"steps": None}, {"steps": []}):
            with self.subTest(publisher=publisher_changes):
                self.elapsed = 0
                verdict, warnings = self.finalize_with_warnings(self.publisher_reader(
                    builder_changes={"started_at": "2026-11-07T20:37:33Z"}, publisher_changes=publisher_changes))
                self.assertEqual(verdict, "infrastructure")
                self.assertEqual(self.elapsed, 0)
                self.assertIn("not after this attempt's start 2026-11-07T20:37:33Z", warnings)

    def test_lag_grace_is_not_restarted_by_pending_reads_of_a_completed_publisher(self):
        good_step = self.publisher_reader().get("/actions/runs/101/attempts/2/jobs?per_page=100")["jobs"][1]["steps"][0]
        late = dict(good_step, completed_at="2026-11-07T20:41:30Z")
        lagging = self.publisher_reader(publisher_changes={"steps": [late]})
        pending = self.publisher_reader(publisher_changes={"steps": None})
        reader = self.publisher_reader()
        reader.get = lambda path: (lagging if self.elapsed % 60 == 0 else pending).get(path)
        verdict, warnings = self.finalize_with_warnings(reader)
        self.assertEqual(verdict, "infrastructure")
        self.assertEqual(self.elapsed, cw.PUBLICATION_LAG_GRACE)
        self.assertIn("execution timestamps out of order", warnings)

    def test_lag_grace_expires_when_later_reads_stay_pending_or_fail(self):
        good_step = self.publisher_reader().get("/actions/runs/101/attempts/2/jobs?per_page=100")["jobs"][1]["steps"][0]
        late = dict(good_step, completed_at="2026-11-07T20:41:30Z")
        lagging = self.publisher_reader(publisher_changes={"steps": [late]})
        pending = self.publisher_reader(publisher_changes={"steps": None})

        class Failing:
            def get(self, path):
                raise EvidenceUnavailable("transient API outage")

        for later in (pending, Failing()):
            with self.subTest(later=type(later).__name__):
                self.elapsed = 0
                reader = self.switching_reader(lagging, later, 30)
                verdict, warnings = self.finalize_with_warnings(reader)
                self.assertEqual(verdict, "infrastructure")
                self.assertEqual(self.elapsed, cw.PUBLICATION_LAG_GRACE)
                self.assertIn("execution timestamps out of order", warnings)

    def test_lag_grace_survives_reads_that_miss_the_publisher(self):
        good_step = self.publisher_reader().get("/actions/runs/101/attempts/2/jobs?per_page=100")["jobs"][1]["steps"][0]
        late = dict(good_step, completed_at="2026-11-07T20:41:30Z")
        lagging = self.publisher_reader(publisher_changes={"steps": [late]})
        builder_only = self.publisher_reader()
        listing = builder_only.get("jobs?per_page=100")
        missing = self.publisher_reader(jobs_changes={"total_count": 1, "jobs": listing["jobs"][:1]})
        for name, reader in (
            ("disappears", self.switching_reader(lagging, missing, 30)),
            ("alternates", self.publisher_reader()),
        ):
            if name == "alternates":
                reader.get = lambda path: (lagging if self.elapsed % 60 == 0 else missing).get(path)
            with self.subTest(publisher=name):
                self.elapsed = 0
                verdict, warnings = self.finalize_with_warnings(reader)
                self.assertEqual(verdict, "infrastructure")
                self.assertEqual(self.elapsed, cw.PUBLICATION_LAG_GRACE)
                self.assertIn("execution timestamps out of order", warnings)

    def test_partial_job_listings_still_report_recorded_failures_at_once(self):
        listing = self.publisher_reader(publisher_changes={"conclusion": "failure"}).get("jobs?per_page=100")
        for jobs_changes in (
            {"total_count": 1, "jobs": listing["jobs"][1:]},
            {"total_count": 3},
        ):
            with self.subTest(jobs=jobs_changes):
                self.elapsed = 0
                verdict, warnings = self.finalize_with_warnings(self.publisher_reader(
                    publisher_changes={"conclusion": "failure"}, jobs_changes=jobs_changes))
                self.assertEqual(verdict, "infrastructure")
                self.assertEqual(self.elapsed, 0)
                self.assertIn("publisher job conclusion failure", warnings)

    def test_recorded_job_failures_decide_before_missing_evidence(self):
        for builder_changes, publisher_changes, reason in (
            ({"conclusion": "failure"}, {"steps": None}, "build job conclusion failure"),
            ({"conclusion": "cancelled", "completed_at": None}, {}, "build job conclusion cancelled"),
            ({"status": "unknown"}, {"steps": []}, "build job status unknown"),
        ):
            with self.subTest(builder=builder_changes, publisher=publisher_changes):
                self.elapsed = 0
                verdict, warnings = self.finalize_with_warnings(
                    self.publisher_reader(builder_changes=builder_changes, publisher_changes=publisher_changes))
                self.assertEqual(verdict, "infrastructure")
                self.assertEqual(self.elapsed, 0)
                self.assertIn(reason, warnings)

    def test_publication_rejects_captured_reused_job_execution(self):
        observation = json.loads((Path(__file__).parent / "fixtures/source-ci-partial-rerun.json").read_bytes())
        reused = dict(observation["job"])
        self.assertEqual(reused["run_attempt"], self.context["attempt"])
        # Project the captured successful receipt job into the builder role;
        # execution timestamps/steps and the relabelled ID stay exactly as read.
        reused["name"] = "validate / sandboxed-build"
        result = cw.finalize(
            self.request,
            self.policy,
            self.context,
            self.evidence,
            reader=self.publisher_reader(
                builder_changes=reused, run_changes={"run_started_at": observation["run_started_at"]}
            ),
        )
        self.assertEqual(result["verdicts"]["publication"], "infrastructure")

    def test_publication_requires_complete_ordered_successful_execution_evidence(self):
        baseline = self.publisher_reader()
        path = "/actions/runs/101/attempts/2/jobs?per_page=100"
        good_step = baseline.get(path)["jobs"][1]["steps"][0]
        cases = [
            {"run_changes": {"run_started_at": value}}
            for value in (None, "", True, "2026-11-07", "2026-02-30T00:00:00Z", "2026-11-07T20:37:33+25:00")
        ]
        cases += [
            {"builder_changes": {"completed_at": None}},
            {"builder_changes": {"started_at": None}},
            {"builder_changes": {"status": "in_progress"}},
            {"builder_changes": {"status": "requested"}},
            {"builder_changes": {"conclusion": "failure"}},
            {"builder_changes": {"completed_at": "2026-11-07T20:37:39Z"}},
            {"publisher_changes": {"started_at": None}},
            {"publisher_changes": {"completed_at": None}},
            {"publisher_changes": {"started_at": "bad timestamp"}},
        ]
        cases += [{"builder_changes": {"completed_at": "2026-11-07T20:40:01Z"}}]
        cases += [{"publisher_changes": {"steps": value}} for value in (None, [], [good_step, good_step])]
        cases += [
            {"publisher_changes": {"steps": [dict(good_step, name="Different step")]}},
            {"publisher_changes": {"steps": [good_step, dict(good_step, conclusion="failure")]}},
        ]
        cases += [
            {"publisher_changes": {"steps": [dict(good_step, **change)]}}
            for change in (
                {"status": "in_progress"},
                {"conclusion": "failure"},
                {"started_at": "2026-11-07T20:33:10Z"},
                {"completed_at": "2026-11-07T20:41:01Z"},
                {"completed_at": "2026-11-07T20:40:29Z"},
                {"completed_at": None},
            )
        ]
        # Completed evidence that a lagging Jobs API can serve (out-of-order
        # times, a missing confirmation step) is re-read for the short grace
        # before the same verdict; definitive mismatches still decide at once.
        lagging = [
            {"builder_changes": {"completed_at": "2026-11-07T20:37:39Z"}},
            {"builder_changes": {"completed_at": "2026-11-07T20:40:01Z"}},
            {"publisher_changes": {"steps": [dict(good_step, name="Different step")]}},
        ] + [
            {"publisher_changes": {"steps": [dict(good_step, **change)]}}
            for change in (
                {"started_at": "2026-11-07T20:33:10Z"},
                {"completed_at": "2026-11-07T20:41:01Z"},
                {"completed_at": "2026-11-07T20:40:29Z"},
            )
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                self.elapsed = 0
                steps = changes.get("publisher_changes", {}).get("steps", [good_step])
                incomplete = (
                    any(
                        value is None or (key == "status" and value in {"in_progress", "requested"})
                        for fields in changes.values()
                        for key, value in fields.items()
                    )
                    or steps == []
                )
                if isinstance(steps, list):
                    incomplete = incomplete or any(
                        value is None or (key == "status" and value == "in_progress")
                        for step in steps
                        if isinstance(step, dict)
                        for key, value in step.items()
                    )
                result = cw.finalize(
                    self.request,
                    self.policy,
                    self.context,
                    self.evidence,
                    reader=self.publisher_reader(**changes),
                )
                self.assertEqual(result["verdicts"]["publication"], "infrastructure")
                expected = 2700 if incomplete else cw.PUBLICATION_LAG_GRACE if changes in lagging else 0
                self.assertEqual(self.elapsed, expected)

    def test_publication_accepts_all_bounded_fraction_lengths_on_supported_python_versions(self):
        for digits in ("1", "12", "123", "1234", "12345", "123456", "1234567", "12345678", "123456789"):
            with self.subTest(fraction=digits):
                self.assertEqual(
                    cw.publication_timestamp("2026-11-07T12:40:00." + digits + "-08:00"),
                    cw.publication_timestamp("2026-11-07T20:40:00Z"),
                )

    def test_publication_requires_runner_isolation_in_the_accepting_response(self):
        initial = self.publisher_reader(publisher_changes={"steps": None})
        later = self.publisher_reader(publisher_changes={"runner_id": None})
        reader = self.publisher_reader()
        reader.get = lambda path: (initial if self.elapsed < 30 else later).get(path)
        result = cw.finalize(self.request, self.policy, self.context, self.evidence, reader=reader)
        self.assertEqual(result["verdicts"]["publication"], "infrastructure")
        self.assertEqual(self.elapsed, 30)

    def test_publication_normalizes_documented_fractional_offset_step_times_and_boundaries(self):
        step = self.publisher_reader().get("/actions/runs/101/attempts/2/jobs?per_page=100")["jobs"][1]["steps"][0]
        step.update(started_at="2026-11-07T12:40:00.000-08:00", completed_at="2026-11-07T12:41:00.999-08:00")
        reader = self.publisher_reader(
            builder_changes={"started_at": "2026-11-07T20:37:34Z", "completed_at": "2026-11-07T20:40:00Z"},
            publisher_changes={"steps": [None, step]},
        )
        result = cw.finalize(self.request, self.policy, self.context, self.evidence, reader=reader)
        self.assertEqual(result["verdicts"]["publication"], "success")

    def test_publication_retries_incomplete_job_evidence_then_accepts_complete_evidence(self):
        complete = self.publisher_reader()
        incomplete = self.publisher_reader(publisher_changes={"steps": None})
        reader = self.publisher_reader()
        reader.get = lambda path: (incomplete if self.elapsed < 30 else complete).get(path)
        result = cw.finalize(self.request, self.policy, self.context, self.evidence, reader=reader)
        self.assertEqual(result["verdicts"]["publication"], "success")
        self.assertEqual(self.elapsed, 30)

    def test_publication_incomplete_evidence_wait_is_bounded(self):
        result = cw.finalize(
            self.request,
            self.policy,
            self.context,
            self.evidence,
            reader=self.publisher_reader(publisher_changes={"steps": []}),
        )
        self.assertEqual(result["verdicts"]["publication"], "infrastructure")
        self.assertEqual(self.elapsed, 2700)

    def finalize_with_warnings(self, reader, context=None):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = cw.finalize(self.request, self.policy, context or self.context, self.evidence, reader=reader)
        return result["verdicts"]["publication"], output.getvalue()

    def settling_reader(self, settle_at, **lagging):
        return self.switching_reader(self.publisher_reader(**lagging), self.publisher_reader(), settle_at)

    def test_publication_rereads_lagging_completed_evidence_until_it_settles(self):
        good_step = self.publisher_reader().get("/actions/runs/101/attempts/2/jobs?per_page=100")["jobs"][1]["steps"][0]
        setup = dict(good_step, name="Set up job", started_at="2026-11-07T20:40:00Z", completed_at="2026-11-07T20:40:01Z")
        for lagging in (
            # The confirmation step record has not arrived yet.
            {"publisher_changes": {"steps": [setup]}},
            # The step record still carries a provisional end after the job's.
            {"publisher_changes": {"steps": [dict(good_step, completed_at="2026-11-07T20:41:30Z")]}},
            # The jobs listing is still partial.
            {"jobs_changes": {"total_count": 3}},
            {"jobs_changes": {"total_count": 1, "jobs": [self.publisher_reader().get("jobs?per_page=100")["jobs"][1]]}},
        ):
            with self.subTest(lagging=lagging):
                self.elapsed = 0
                verdict, warnings = self.finalize_with_warnings(self.settling_reader(60, **lagging))
                self.assertEqual(verdict, "success")
                self.assertEqual(self.elapsed, 60)
                self.assertEqual(warnings, "")

    def test_publication_lag_grace_is_bounded_and_explains_the_rejection(self):
        good_step = self.publisher_reader().get("/actions/runs/101/attempts/2/jobs?per_page=100")["jobs"][1]["steps"][0]
        late = dict(good_step, completed_at="2026-11-07T20:41:30Z")
        verdict, warnings = self.finalize_with_warnings(self.publisher_reader(publisher_changes={"steps": [late]}))
        self.assertEqual(verdict, "infrastructure")
        self.assertEqual(self.elapsed, cw.PUBLICATION_LAG_GRACE)
        self.assertEqual(len(warnings.splitlines()), 1)
        self.assertTrue(warnings.startswith("::warning::source candidate publication not verified: "))
        self.assertIn("execution timestamps out of order", warnings)
        self.assertIn("confirm end 2026-11-07T20:41:30Z", warnings)
        self.assertIn("publish end 2026-11-07T20:41:00Z", warnings)
        # A lagging read that settles into a definitive mismatch decides at once.
        self.elapsed = 0
        verdict, warnings = self.finalize_with_warnings(
            self.switching_reader(self.publisher_reader(publisher_changes={"steps": [late]}),
                                  self.publisher_reader(publisher_changes={"conclusion": "failure"}), 30)
        )
        self.assertEqual(verdict, "infrastructure")
        self.assertEqual(self.elapsed, 30)
        self.assertIn("publisher job conclusion failure", warnings)

    def switching_reader(self, first, second, at):
        reader = self.publisher_reader()
        reader.get = lambda path: (first if self.elapsed < at else second).get(path)
        return reader

    def test_definitive_publication_mismatches_fail_at_once_with_a_reason(self):
        selector = dict(group="TauCetiQueueControl", labels=["self-hosted", "tauceti-fleet-queue-control"])
        context = dict(self.context, publisher_runner=selector)
        isolated = dict(runner_group_id=6, runner_group_name="taucetiqueuecontrol", labels=selector["labels"])
        for changes, run_changes, context_used, reason in (
            ({"runner_id": 9001}, {}, None, "publisher did not acquire the caller's isolated runner"),
            (dict(isolated, labels=["self-hosted", "tauceti-fleet-pr"]), {}, context,
             "labels [self-hosted,tauceti-fleet-pr]"),
            ({"conclusion": "failure"}, {}, None, "publisher job conclusion failure"),
            ({"runner_id": None}, {}, None, "completed publisher has runner_id None"),
            ({"steps": [None, {}]}, {}, None, "publisher confirmation step missing"),
            ({}, {"head_sha": "0" * 40}, None, "ValueError: evidence does not belong to the expected workflow"),
        ):
            with self.subTest(changes=changes, run_changes=run_changes):
                self.elapsed = 0
                verdict, warnings = self.finalize_with_warnings(
                    self.publisher_reader(publisher_changes=changes, run_changes=run_changes), context_used
                )
                self.assertEqual(verdict, "infrastructure")
                self.assertIn(reason, warnings)
                self.assertEqual(len(warnings.splitlines()), 1)
                # A missing confirmation among recorded steps can be lag; everything else is final.
                expected = cw.PUBLICATION_LAG_GRACE if reason.startswith("publisher confirmation") else 0
                self.assertEqual(self.elapsed, expected)

    def test_publication_warning_cannot_inject_workflow_commands(self):
        selector = dict(group="TauCetiQueueControl", labels=["self-hosted", "tauceti-fleet-queue-control"])
        context = dict(self.context, publisher_runner=selector)
        hostile = dict(runner_group_id=6, runner_group_name="taucetiqueuecontrol",
                       labels=["self-hosted", "x\n::error::%0Ainjected\r::add-mask::y"])
        verdict, warnings = self.finalize_with_warnings(self.publisher_reader(publisher_changes=hostile), context)
        self.assertEqual(verdict, "infrastructure")
        self.assertEqual(warnings.count("\n"), 1)
        self.assertEqual(warnings.count("::"), 2)
        self.assertTrue(warnings.startswith("::warning::"))
        self.assertNotIn("%", warnings)
        self.assertNotIn("\r", warnings)

    def test_failed_finalize_names_its_verdicts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            evidence, output = root / "evidence.json", root / "result.json"
            evidence.write_text(json.dumps(self.evidence))
            stdout = io.StringIO()
            with (
                patch.object(cw, "context_from_environment", return_value=self.context),
                patch.object(cw, "load_request", return_value=(self.request, self.policy)),
                patch.object(cw, "GitHubEvidence",
                             return_value=self.publisher_reader(publisher_changes={"conclusion": "cancelled"})),
                contextlib.redirect_stdout(stdout),
            ):
                code = cw.main(["finalize", "--policy", "trusted.json", "--configuration", "trusted.toml",
                                "--evidence", str(evidence), "--output", str(output)])
        self.assertEqual(code, 1)
        self.assertEqual(
            stdout.getvalue().splitlines(),
            [
                "::warning::source candidate publication not verified: publisher job conclusion cancelled",
                "::warning::source candidate finalize verdicts: build=success, bump_guard=success,"
                " publication=infrastructure, scope=success",
            ],
        )

    def test_publication_observation_retries_a_transient_api_failure_within_the_deadline(self):
        reader = self.publisher_reader()
        original = reader.get
        reads, elapsed = [], [0]

        def transient(path):
            reads.append(path)
            if len(reads) == 1:
                raise EvidenceUnavailable("transient API outage")
            return original(path)

        reader.get = transient
        verdict = cw.publication_verdict(
            self.request,
            self.policy,
            self.context,
            reader,
            clock=lambda: elapsed[0],
            sleep=lambda delay: elapsed.__setitem__(0, elapsed[0] + delay),
        )
        self.assertEqual(verdict, "success")
        self.assertEqual(elapsed, [30])

    def test_no_tested_identity_is_an_infrastructure_result_without_a_publication_claim(self):
        evidence = dict(self.evidence, tested_commit="", tested_tree="", build_state="failure", job_result="failure")
        result = cw.finalize(self.request, self.policy, self.context, evidence)
        self.assertIsNone(result["tested"])
        self.assertEqual(result["verdicts"]["build"], "infrastructure")
        metadata = dict(run(self.request, self.policy), conclusion="failure")
        verdicts = cc.verify_result(self.request, self.policy, result, metadata, run_id=101, attempt=2)
        self.assertEqual(verdicts["publication"], "infrastructure")

    def test_required_publication_cannot_be_downgraded_by_job_outputs(self):
        result = cw.finalize(self.request, self.policy, self.context, dict(self.evidence, publication_staged="false"))
        self.assertEqual(result["verdicts"]["publication"], "infrastructure")

    def test_uncompleted_scope_pin_and_member_size_checks_are_infrastructure(self):
        for field, verdict in (
            ("scope_complete", "scope"),
            ("size_complete", "scope"),
            ("pins_known", "bump_guard"),
            ("bump_complete", "bump_guard"),
        ):
            with self.subTest(field=field):
                result = cw.finalize(
                    self.request,
                    self.policy,
                    self.context,
                    dict(self.evidence, **{field: "", verdict if verdict != "bump_guard" else "bump_guard": "failure"}),
                    reader=self.publisher_reader(),
                )
                self.assertEqual(result["verdicts"][verdict], "infrastructure")

    def test_decided_scope_rejection_survives_later_incomplete_checks(self):
        result = cw.finalize(
            self.request,
            self.policy,
            self.context,
            dict(self.evidence, scope="failure", scope_rejected="1", size_complete="", build_outcome="skipped"),
        )
        self.assertEqual(result["verdicts"]["scope"], "failure")
        self.assertEqual(cc.classify_verdicts(result["verdicts"]), "policy_failure")

    def test_failed_pre_build_source_check_is_a_source_failure(self):
        failed = dict(self.evidence, build_state="failure", job_result="failure", build_outcome="skipped")
        result = cw.finalize(self.request, self.policy, self.context, dict(failed, source_check="failure"))
        self.assertEqual(result["verdicts"]["build"], "failure")
        self.assertEqual(cc.classify_verdicts(result["verdicts"]), "source_failure")
        for evidence in (failed, dict(failed, source_check="failure", infrastructure="1")):
            with self.subTest(evidence=evidence):
                result = cw.finalize(self.request, self.policy, self.context, evidence)
                self.assertEqual(cc.classify_verdicts(result["verdicts"]), "infrastructure")

    def test_explicitly_unrequired_publication_remains_bound_to_policy(self):
        config = replace(self.policy, require_publication=False)
        req = request(config)
        result = cw.finalize(req, config, context(req, config), self.evidence)
        self.assertEqual(result["verdicts"]["publication"], "not_required")

    def test_bootstrap_publication_and_cache_staging_follow_the_request_lane(self):
        lax = replace(self.policy, require_publication=False)
        cases = (
            (None, self.policy, "true", "true"),
            (None, lax, "false", "true"),
            ("pr", self.policy, "false", "false"),
            ("pr", lax, "false", "false"),
        )
        for lane, config, publication, staging in cases:
            with self.subTest(lane=lane, required=config.require_publication), tempfile.TemporaryDirectory() as d:
                conf = Path(d) / "tauceti.toml"
                conf.write_bytes(CONFIG)
                req = replace(request(config), lane=lane)
                env = cw.bootstrap(req, config, context(req, config), conf, Path(d) / "scripts")
                self.assertEqual(env["CI_SOURCE_REQUIRE_PUBLICATION"], publication)
                self.assertEqual(env["CI_SOURCE_STAGE_CACHE"], staging)

    def test_pr_lane_finalizes_without_publication_even_if_outputs_were_staged(self):
        req = replace(self.request, lane="pr")
        ctx = context(req, self.policy)
        reader = unittest.mock.Mock()
        for staged in ("true", "false"):
            with self.subTest(staged=staged):
                result = cw.finalize(
                    req, self.policy, ctx, dict(self.evidence, publication_staged=staged), reader=reader
                )
                self.assertEqual(
                    result["verdicts"],
                    {"build": "success", "scope": "success", "bump_guard": "success", "publication": "not_required"},
                )
                self.assertEqual(result["request"]["lane"], "pr")
                self.assertEqual(cc.classify_verdicts(result["verdicts"]), "passed")
        reader.get.assert_not_called()
        failed = cw.finalize(req, self.policy, ctx, dict(self.evidence, build_state="failure", job_result="failure"))
        self.assertEqual(failed["verdicts"]["build"], "failure")
        self.assertEqual(failed["verdicts"]["publication"], "not_required")



class Evidence(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.CandidateContracts()
        fixture.setUp()
        self.fixture = fixture
        self.metadata, self.raw = fixture.archive()

    def reader(self, *, current_attempt=2):
        fixture, metadata, raw = self.fixture, self.metadata, self.raw

        class Reader(GitHubEvidence):
            def __init__(self):
                super().__init__(fixture.policy, token="execution-fixture-token", token_origin=GITHUB)
                self.reads = []
                self.run_reads = 0

            def _read(self, req, limit):
                self.reads.append(req.full_url)
                return json.dumps({"id": 43, "full_name": "team/Tools"}).encode()

            def get(self, path):
                self.reads.append(path)
                if path == "/actions/runs/101":
                    self.run_reads += 1
                    return dict(fixture.run, run_attempt=current_attempt if self.run_reads > 1 else 2)
                if path.startswith("/actions/runs/101/artifacts?"):
                    return {"total_count": 1, "artifacts": [metadata]}
                if path == "/actions/artifacts/202":
                    return metadata
                raise AssertionError(path)

            def artifact_bytes(self, artifact_id):
                if artifact_id != 202:
                    raise AssertionError(artifact_id)
                return raw

        return Reader()

    def test_evidence_reader_checks_authenticated_metadata_again_after_download(self):
        reader = self.reader()
        result = reader.result(self.fixture.request, run_id=101, attempt=2)
        self.assertEqual(result["kind"], "result")
        self.assertEqual(result["verdicts"], self.fixture.verdicts)
        self.assertEqual(reader.run_reads, 2)
        self.assertIn("/actions/artifacts/202", reader.reads)
        with self.assertRaises(EvidenceUnavailable):
            self.reader(current_attempt=3).result(self.fixture.request, run_id=101, attempt=2)

    def test_evidence_reader_rejects_partial_or_duplicate_artifacts(self):
        for listing in (
            {"total_count": 2, "artifacts": []},
            {"total_count": 2, "artifacts": [self.metadata, self.metadata]},
        ):
            reader = self.reader()
            original = reader.get
            reader.get = lambda path, original=original, listing=listing: (
                listing if "/artifacts?" in path else original(path)
            )
            with self.subTest(listing=listing), self.assertRaises(EvidenceUnavailable):
                reader.result(self.fixture.request, run_id=101, attempt=2)

    def test_github_token_is_removed_before_the_artifact_storage_redirect(self):
        calls = []
        raw = self.raw

        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def read(self, size):
                return raw[:size]

        class Opener:
            def open(self, req, *, timeout):
                calls.append(req)
                if len(calls) == 1:
                    raise urllib.error.HTTPError(
                        req.full_url,
                        302,
                        "Found",
                        {"Location": "https://storage.example/signed?token=artifact"},
                        io.BytesIO(),
                    )
                return Response()

        reader = GitHubEvidence(self.fixture.policy, token="execution-token", token_origin=GITHUB, opener=Opener())
        self.assertEqual(reader.artifact_bytes(202), raw)
        self.assertEqual(calls[0].get_header("Authorization"), "Bearer execution-token")
        self.assertIsNone(calls[1].get_header("Authorization"))
        self.assertNotIn("execution-token", calls[1].full_url)


class PinGuard(unittest.TestCase):
    def test_source_bump_policy_distinguishes_external_failure_from_rejected_pins(self):
        config = policy()
        req = request(config)
        cases = [
            (None, {"BUMP_VALIDATED": "1"}),
            (ConfigError("backwards pin"), {"BUMP_BAD": "1", "INFRA": "1"}),
            (subprocess.CalledProcessError(1, ["gh", "api"]), {"INFRA": "1"}),
            (ResolutionUnavailable("toolchain unavailable"), {"INFRA": "1"}),
        ]
        for error, expected in cases:
            with (
                self.subTest(error=error),
                patch.object(cw, "load", return_value=parse(CONFIG)),
                patch("tauceti_tools.upstreams.guard", side_effect=error),
            ):
                self.assertEqual(
                    cw.bump_policy(req, config, context(req, config), "trusted.toml", "base", "mergebase", "pr"),
                    expected,
                )

    def test_member_policy_cli_stops_the_build_after_persisting_rejection_evidence(self):
        config = policy()
        req = request(config)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rejection = {"SOURCE_SIZE_POLICY_COMPLETE": "1", "TOO_LARGE": "1"}
            with (
                patch.object(cw, "load_request", return_value=(req, config)),
                patch.object(cw, "context_from_environment", return_value=context(req, config)),
                patch.object(cw, "member_size_policy", return_value=rejection),
            ):
                status = cw.main(
                    [
                        "member-policy",
                        "--policy",
                        "trusted-policy.json",
                        "--configuration",
                        "trusted.toml",
                        "--workspace",
                        str(root),
                        "--output",
                        str(root / "member-policy.json"),
                        "--github-env",
                        str(root / "environment"),
                    ]
                )
            self.assertEqual(status, 1)
            self.assertEqual(json.loads((root / "member-policy.json").read_text()), rejection)
            self.assertIn("TOO_LARGE=1\n", (root / "environment").read_text())

    def member_policy(
        self, *, added_lines=0, existing_lines=0, pin_changed=False, binary=False, orphan=False, moved_lines=0,
        github=False, read=None,
    ):
        config = policy()
        if github:
            config = replace(config, member_sources=(config.source, config.execution))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            writer = root / "writer"
            subprocess.run(["git", "init", "-q", str(writer)], check=True)
            env = dict(
                os.environ,
                GIT_AUTHOR_NAME="Fixture",
                GIT_AUTHOR_EMAIL="fixture@example.invalid",
                GIT_COMMITTER_NAME="Fixture",
                GIT_COMMITTER_EMAIL="fixture@example.invalid",
                GIT_CONFIG_GLOBAL="/dev/null",
                GIT_CONFIG_NOSYSTEM="1",
            )

            def git(*args):
                return (
                    subprocess.check_output(["git", "-C", str(writer), *args], env=env, stderr=subprocess.DEVNULL)
                    .decode()
                    .strip()
                )

            (writer / "Old.lean").write_text("old\n")
            (writer / "lean-toolchain").write_text("leanprover/lean4:v4.35.0\n")
            if moved_lines:
                (writer / "Moved.lean").write_text("".join(f"line {i}\n" for i in range(moved_lines)))
            git("add", ".")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")
            if moved_lines:
                (writer / "Moved").mkdir()
                git("mv", "Moved.lean", "Moved/Basic.lean")
            if added_lines:
                (writer / "New.lean").write_text("new\n" * added_lines)
            if existing_lines:
                (writer / "Old.lean").write_text("old\n" + "new\n" * existing_lines)
            if pin_changed:
                (writer / "lean-toolchain").write_text("leanprover/lean4:v4.36.0\n")
            if binary:
                (writer / "Binary.lean").write_bytes(b"\0unreadable line statistics\n")
            git("add", ".")
            git("commit", "-qm", "candidate")
            head, tree = git("rev-parse", "HEAD"), git("rev-parse", "HEAD^{tree}")
            member_head = head
            if orphan:
                git("checkout", "--orphan", "unrelated", "-q")
                git("commit", "-qm", "unrelated root")
                member_head = git("rev-parse", "HEAD")
            workspace = root / "job"
            workspace.mkdir()
            subprocess.run(
                ["git", "clone", "-q", "--bare", str(writer), str(workspace / ".ci-source.git")], check=True, env=env
            )
            source = config.execution if github else None
            req = replace(request(config), head=head, base=base, tree=tree,
                          members=(cc.Member(17, member_head, source),))
            return cw.member_size_policy(req, config, context(req, config), workspace,
                                         read=read and partial(read, member_head))

    def test_an_admin_large_refactor_label_lifts_the_caps_for_a_github_member_only(self):
        reads = []

        def read(head, path):
            reads.append(path)
            if path == "repos/team/Execution/pulls/17":
                return {"head": {"sha": head}, "labels": [{"name": "large-refactor"}]}
            if "/events?" in path:
                return [{"id": 1, "event": "labeled", "label": {"name": "large-refactor"},
                         "actor": {"login": "admin", "id": 5}, "created_at": "2100-01-01T00:00:00Z"}]
            return {"role_name": "admin", "user": {"id": 5}}

        exempt = self.member_policy(existing_lines=3001, github=True, read=read)
        self.assertEqual(exempt, {"SOURCE_SIZE_POLICY_COMPLETE": "1", "LARGE_REFACTOR_MEMBERS": "17"})
        self.assertEqual(reads[0], "repos/team/Execution/pulls/17")
        # A member of the native forge is never looked up on GitHub.
        reads.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            native = self.member_policy(existing_lines=3001, read=read)
        self.assertEqual(native["TOO_LARGE"], "1")
        self.assertEqual(reads, [])
        # Without the label the caps apply.
        with contextlib.redirect_stdout(io.StringIO()):
            unlabelled = self.member_policy(
                existing_lines=3001, github=True,
                read=lambda head, path: {"head": {"sha": head}, "labels": []})
        self.assertEqual(unlabelled["TOO_LARGE"], "1")

    def test_retained_member_new_file_and_total_size_guards_use_real_local_objects(self):
        def flags(**kwargs):
            values = self.member_policy(**kwargs)
            values.pop("rejected_members", None)
            return values

        self.assertEqual(flags(added_lines=1251), {"SOURCE_SIZE_POLICY_COMPLETE": "1", "NEWFILE_TOO_LONG": "1"})
        self.assertEqual(flags(existing_lines=3001), {"SOURCE_SIZE_POLICY_COMPLETE": "1", "TOO_LARGE": "1"})
        self.assertEqual(self.member_policy(existing_lines=3001, pin_changed=True), {"SOURCE_SIZE_POLICY_COMPLETE": "1"})
        # Binary content is measurable (zero lines), and the text-content guard rejects the member.
        with contextlib.redirect_stdout(io.StringIO()):
            binary = self.member_policy(binary=True)
        self.assertEqual({key: value for key, value in binary.items() if key != "rejected_members"},
                         {"SOURCE_SIZE_POLICY_COMPLETE": "1", "CONTENT_FORBIDDEN": "1"})
        (record,) = binary["rejected_members"]
        self.assertIn("Binary.lean contains a NUL byte", record["reasons"][0])
        # A moved file is neither new nor a full rewrite, matching the PR CI review-size guard.
        self.assertEqual(self.member_policy(moved_lines=2500), {"SOURCE_SIZE_POLICY_COMPLETE": "1"})
        self.assertEqual(
            flags(added_lines=1, orphan=True),
            {"SOURCE_SIZE_POLICY_COMPLETE": "1", "SOURCE_MEMBER_POLICY_REJECTED": "1"},
        )

    def test_rejected_members_are_named_for_targeted_withdrawal(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            values = self.member_policy(existing_lines=3001)
        (record,) = values["rejected_members"]
        self.assertEqual(record["source_pr"], 17)
        self.assertEqual(record["source"], policy().source.record())
        self.assertEqual(record["source_forge"], policy().source.repository.forge.key)
        self.assertRegex(record["head"], "^[0-9a-f]{40}$")
        self.assertEqual((record["additions"], record["deletions"], record["files"]), (3001, 0, 1))
        self.assertIn("too large to review", record["reasons"][0])
        (line,) = [x for x in output.getvalue().splitlines() if x.startswith(cw.MEMBER_REJECTION_PREFIX)]
        self.assertEqual(json.loads(line[len(cw.MEMBER_REJECTION_PREFIX):]), record)
        with contextlib.redirect_stdout(io.StringIO()):
            (orphan,) = self.member_policy(added_lines=1, orphan=True)["rejected_members"]
        self.assertEqual(orphan["reasons"], ["no merge base with the candidate base"])
        self.assertNotIn("additions", orphan)

    def chain_policy(self, *, split, forgejo=False, extra_trailer=False):
        """A two-member queue chain: member 17 accepted a 1251-line new file; the chain commit for
        it either keeps it (`split=False`) or carries a repair that split it into two files."""
        config = policy()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            writer = root / "writer"
            subprocess.run(["git", "init", "-q", "-b", "main", str(writer)], check=True)
            env = dict(
                os.environ,
                GIT_AUTHOR_NAME="Fixture",
                GIT_AUTHOR_EMAIL="fixture@example.invalid",
                GIT_COMMITTER_NAME="Fixture",
                GIT_COMMITTER_EMAIL="fixture@example.invalid",
                GIT_CONFIG_GLOBAL="/dev/null",
                GIT_CONFIG_NOSYSTEM="1",
            )

            def git(*args):
                return (
                    subprocess.check_output(["git", "-C", str(writer), *args], env=env, stderr=subprocess.DEVNULL)
                    .decode()
                    .strip()
                )

            (writer / "Old.lean").write_text("old\n")
            git("add", ".")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")
            git("checkout", "-qb", "pr17")
            (writer / "New.lean").write_text("new\n" * 1251)
            git("add", ".")
            git("commit", "-qm", "member 17")
            accepted17 = git("rev-parse", "HEAD")
            git("checkout", "-q", base)
            git("checkout", "-qb", "pr18")
            (writer / "Other.lean").write_text("other\n" * 10)
            git("add", ".")
            git("commit", "-qm", "member 18")
            accepted18 = git("rev-parse", "HEAD")
            git("checkout", "-q", base)
            git("checkout", "-qb", "chain")
            repository = "forgejo/operator/source@7" if forgejo else "TauCetiProject/TauCeti"
            if split:
                (writer / "New.lean").write_text("new\n" * 650)
                (writer / "New2.lean").write_text("new\n" * 601)
            else:
                (writer / "New.lean").write_text("new\n" * 1251)
            git("add", ".")
            forged = f"\n\nAccepted-Head: {accepted18}" if extra_trailer else ""
            git("commit", "-qm", f"member 17\n\nSource-PR: {repository}#17\nAccepted-Head: {accepted17}"
                + "\n\nRepair: split New.lean in two." + forged)
            first = git("rev-parse", "HEAD")
            (writer / "Other.lean").write_text("other\n" * 10)
            git("add", ".")
            git("commit", "-qm", f"member 18\n\nSource-PR: {repository}#18\nAccepted-Head: {accepted18}")
            head, tree = git("rev-parse", "HEAD"), git("rev-parse", "HEAD^{tree}")
            workspace = root / "job"
            workspace.mkdir()
            subprocess.run(
                ["git", "clone", "-q", "--bare", "--mirror", str(writer), str(workspace / ".ci-source.git")],
                check=True, env=env,
            )
            members = (cc.Member(17, accepted17), cc.Member(18, accepted18))
            req = replace(request(config), head=head, base=base, tree=tree, members=members)
            with contextlib.redirect_stdout(io.StringIO()):
                return cw.member_size_policy(req, config, context(req, config), workspace), first, base

    def test_member_policy_measures_each_members_commit_as_it_sits_in_the_batch_chain(self):
        # The accepted head adds a 1251-line new file; a repair in the batch split it, which lands.
        values, _, _ = self.chain_policy(split=True)
        self.assertEqual(values, {"SOURCE_SIZE_POLICY_COMPLETE": "1"})
        values, _, _ = self.chain_policy(split=True, forgejo=True)
        self.assertEqual(values, {"SOURCE_SIZE_POLICY_COMPLETE": "1"})
        values, first, base = self.chain_policy(split=False)
        (record,) = values.pop("rejected_members")
        self.assertEqual(values, {"SOURCE_SIZE_POLICY_COMPLETE": "1", "NEWFILE_TOO_LONG": "1"})
        self.assertEqual((record["source_pr"], record["measured"]), (17, "batch-commit"))
        self.assertEqual((record["batch_commit"], record["parent"]), (first, base))
        self.assertRegex(record["head"], "^[0-9a-f]{40}$")
        self.assertNotEqual(record["head"], first)

    def test_member_policy_measures_the_accepted_head_when_the_chain_commit_is_ambiguous(self):
        # Two distinct Accepted-Head values on member 17's commit: it is not mapped, so its accepted
        # head (the unsplit file) is measured, which no in-batch repair can satisfy.
        values, _, _ = self.chain_policy(split=True, extra_trailer=True)
        (record,) = values["rejected_members"]
        self.assertEqual((record["source_pr"], record["measured"]), (17, "accepted-head"))
        self.assertNotIn("batch_commit", record)

    def test_member_policy_cli_keeps_member_records_out_of_the_workflow_environment(self):
        config = policy()
        req = request(config)
        record = {"source_pr": 17, "head": "a" * 40, "reasons": ["too large"]}
        rejection = {"SOURCE_SIZE_POLICY_COMPLETE": "1", "TOO_LARGE": "1", "rejected_members": [record]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with (
                patch.object(cw, "load_request", return_value=(req, config)),
                patch.object(cw, "context_from_environment", return_value=context(req, config)),
                patch.object(cw, "member_size_policy", return_value=rejection),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                status = cw.main(
                    ["member-policy", "--policy", "trusted-policy.json", "--configuration", "trusted.toml",
                     "--workspace", str(root), "--output", str(root / "member-policy.json"),
                     "--github-env", str(root / "environment")]
                )
            self.assertEqual(status, 1)
            self.assertEqual(json.loads((root / "member-policy.json").read_text())["rejected_members"], [record])
            # Without an execution read credential no approval can be read: restricted paths are refused.
            self.assertEqual(
                (root / "environment").read_text(),
                "SOURCE_SIZE_POLICY_COMPLETE=1\nTOO_LARGE=1\nSOURCE_SCOPE_REFUSED=1\n",
            )

    def test_source_pin_changes_use_the_configured_upstream_guard_without_legacy_source_bindings(self):
        root_tools = Path(__file__).resolve().parents[1]
        script = root_tools / "tauceti_tools/assets/scripts/check-bump.sh"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("base", "mergebase", "candidate"):
                (root / name).mkdir()
                (root / name / "lakefile.toml").write_text('name="Example"\n')
                (root / name / "lean-toolchain").write_text("leanprover/lean4:v4.35.0\n")
            (root / "candidate/lean-toolchain").write_text("leanprover/lean4:v4.36.0\n")
            package = root / "tauceti_tools"
            package.mkdir()
            (package / "__init__.py").touch()
            (package / "__main__.py").write_text(
                "import sys\nfrom pathlib import Path\nassert sys.argv[1:3]==['upstreams','guard']\nPath('native-pin-guard-called').touch()\n"
            )
            env = dict(
                os.environ,
                TAUCETI_CONF_SNAPSHOT=str(root / "trusted.toml"),
                TAUCETI_SOURCE_CANDIDATE="true",
                PYTHONPATH=str(root),
            )
            env.pop("TAUCETI_REPO", None)
            child = subprocess.run(
                ["bash", str(script), str(root / "base"), str(root / "mergebase"), str(root / "candidate")],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
            self.assertTrue((root / "native-pin-guard-called").exists())


REFUSED = {"SOURCE_SCOPE_REFUSED": "1"}


class ScopeApproval(unittest.TestCase):
    """`member_scope_approval`: restricted paths in a source candidate need the queue's recorded
    admin approval of the exact GitHub member whose own commit changes them."""

    def chain(self, *, repair_restricted=False, native_restricted=False, commits=None, files17=None):
        """Member 17 (GitHub) changes AGENTS.md and Math/A.lean; member 18 changes Math/B.lean
        (and AGENTS.md too with `repair_restricted`). Returns (request, policy, workspace, heads)."""
        config = policy()
        config = replace(config, member_sources=(config.source, config.execution))
        root = Path(tempfile.mkdtemp(dir=self.directory.name))
        writer = root / "writer"
        subprocess.run(["git", "init", "-q", "-b", "main", str(writer)], check=True)
        env = dict(
            os.environ,
            GIT_AUTHOR_NAME="Fixture",
            GIT_AUTHOR_EMAIL="fixture@example.invalid",
            GIT_COMMITTER_NAME="Fixture",
            GIT_COMMITTER_EMAIL="fixture@example.invalid",
            GIT_CONFIG_GLOBAL="/dev/null",
            GIT_CONFIG_NOSYSTEM="1",
        )

        def git(*args):
            return subprocess.check_output(
                ["git", "-C", str(writer), *args], env=env, stderr=subprocess.DEVNULL
            ).decode().strip()

        def write(files):
            for name, text in files.items():
                (writer / name).parent.mkdir(parents=True, exist_ok=True)
                (writer / name).write_text(text)
            git("add", ".")

        write({"Math/Old.lean": "old\n", "AGENTS.md": "agents\n"})
        git("commit", "-qm", "base")
        base = git("rev-parse", "HEAD")
        files17 = files17 or {"AGENTS.md": "approved agents\n", "Math/A.lean": "a\n"}
        files18 = {"Math/B.lean": "b\n", **({"scripts/x.py": "x\n"} if native_restricted else {})}
        heads = {}
        for number, files in ((17, files17), (18, files18)):
            git("checkout", "-q", base)
            git("checkout", "-qb", f"pr{number}")
            write(files)
            git("commit", "-qm", f"member {number}")
            heads[number] = git("rev-parse", "HEAD")
        git("checkout", "-q", base)
        git("checkout", "-qb", "chain")
        sources = {17: "team/Execution", 18: "forgejo/team/Math@41" if native_restricted else "team/Execution"}
        for number, files in commits or ((17, files17), (18, files18)):
            if number == 18 and repair_restricted:
                files = {**files, "AGENTS.md": "repaired agents\n"}
            write(files)
            git("commit", "-qm", f"member {number}\n\nSource-PR: {sources[number]}#{number}\nAccepted-Head: {heads[number]}")
        head, tree = git("rev-parse", "HEAD"), git("rev-parse", "HEAD^{tree}")
        workspace = root / "job"
        workspace.mkdir()
        subprocess.run(
            ["git", "clone", "-q", "--bare", "--mirror", str(writer), str(workspace / ".ci-source.git")],
            check=True, env=env,
        )
        members = (
            cc.Member(17, heads[17], config.execution),
            cc.Member(18, heads[18], config.source if native_restricted else config.execution),
        )
        req = replace(request(config), head=head, base=base, tree=tree, members=members)
        return req, config, workspace, heads, base

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

    def approve(self, req, config, workspace, *, feed, admins=(5,)):
        checked = []

        def administrator(actor):
            checked.append(actor)
            return actor in admins

        approvals = feed if callable(feed) else (lambda: feed)
        with contextlib.redirect_stdout(io.StringIO()):
            result = cw.member_scope_approval(
                req, config, context(req, config), workspace,
                approvals=approvals, administrator=administrator, lean_root="Math",
            )
        return result, checked

    def test_an_admin_approval_of_the_exact_member_head_approves_its_restricted_paths(self):
        req, config, workspace, heads, base = self.chain()
        record = {"pr": 17, "actor_id": 5, "head_sha": heads[17], "merge_base_sha": base}
        self.assertEqual(self.approve(req, config, workspace, feed=[record]), ({"SOURCE_SCOPE_APPROVED": "1"}, [5]))

    def test_missing_stale_or_non_admin_approvals_never_approve(self):
        req, config, workspace, heads, base = self.chain()
        record = {"pr": 17, "actor_id": 5, "head_sha": heads[17], "merge_base_sha": base}
        cases = {
            "no approval": [],
            "another PR": [{**record, "pr": 18}],
            "an older head": [{**record, "head_sha": heads[18]}],
            "another merge base": [{**record, "merge_base_sha": heads[18]}],
            "an extra field": [{**record, "paths": ["AGENTS.md"]}],
            "two approvals": [record, {**record, "actor_id": 6}],
        }
        for name, feed in cases.items():
            with self.subTest(name):
                self.assertEqual(self.approve(req, config, workspace, feed=feed)[0], REFUSED)
        self.assertEqual(self.approve(req, config, workspace, feed=[record], admins=())[0], REFUSED)

        def unavailable():
            raise OSError("feed down")

        unknown = {"SOURCE_SCOPE_APPROVAL_UNAVAILABLE": "1"}
        self.assertEqual(self.approve(req, config, workspace, feed=unavailable)[0], unknown)
        self.assertEqual(self.approve(req, config, workspace, feed={"scope_approvals": [record]})[0], unknown)

        def failing(actor):
            raise EvidenceUnavailable("permission read failed")

        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                cw.member_scope_approval(req, config, context(req, config), workspace,
                                         approvals=lambda: [record], administrator=failing, lean_root="Math"),
                unknown,
            )

    def test_another_members_commit_never_borrows_the_approval(self):
        # A repair that adds an approved path to another member's commit is not approved.
        req, config, workspace, heads, base = self.chain(repair_restricted=True)
        records = [
            {"pr": 17, "actor_id": 5, "head_sha": heads[17], "merge_base_sha": base},
            {"pr": 18, "actor_id": 5, "head_sha": heads[18], "merge_base_sha": base},
        ]
        self.assertEqual(self.approve(req, config, workspace, feed=records)[0], REFUSED)

    def test_the_member_commit_must_carry_the_approved_content(self):
        req, config, workspace, heads, base = self.chain(
            commits=((17, {"AGENTS.md": "changed in the batch\n", "Math/A.lean": "a\n"}), (18, {"Math/B.lean": "b\n"})))
        record = {"pr": 17, "actor_id": 5, "head_sha": heads[17], "merge_base_sha": base}
        self.assertEqual(self.approve(req, config, workspace, feed=[record])[0], REFUSED)

    def test_lake_configuration_and_pathspec_like_names_are_checked_literally(self):
        files = {"lakefile.toml": "x\n", "Math/A.lean": "a\n"}
        req, config, workspace, heads, base = self.chain(files17=files)
        record = {"pr": 17, "actor_id": 5, "head_sha": heads[17], "merge_base_sha": base}
        self.assertEqual(self.approve(req, config, workspace, feed=[record])[0], REFUSED)
        # A name Git would read as a pattern is compared as itself: an edited `docs/[ab].md` is caught.
        files = {"docs/[ab].md": "approved\n", "docs/a.md": "a\n"}
        req, config, workspace, heads, base = self.chain(
            files17=files, commits=((17, {"docs/[ab].md": "edited\n", "docs/a.md": "a\n"}),))
        req = replace(req, members=(req.members[0],))
        record = {"pr": 17, "actor_id": 5, "head_sha": heads[17], "merge_base_sha": base}
        self.assertEqual(self.approve(req, config, workspace, feed=[record])[0], REFUSED)

    def test_a_native_member_is_never_approved(self):
        req, config, workspace, heads, base = self.chain(native_restricted=True)
        records = [
            {"pr": 17, "actor_id": 5, "head_sha": heads[17], "merge_base_sha": base},
            {"pr": 18, "actor_id": 5, "head_sha": heads[18], "merge_base_sha": base},
        ]
        self.assertEqual(self.approve(req, config, workspace, feed=records)[0], REFUSED)

    def test_a_candidate_without_restricted_paths_reads_no_approval(self):
        req, config, workspace, heads, base = self.chain(
            commits=((18, {"Math/B.lean": "b\n"}),))
        req = replace(req, members=(req.members[1],))

        def unread():
            raise AssertionError("the feed is read only for restricted paths")

        self.assertEqual(self.approve(req, config, workspace, feed=unread), ({}, []))


class NativeGuard(unittest.TestCase):
    def test_finalizer_write_fence_allows_only_the_selected_execution_commit(self):
        env = {"TAUCETI_SOURCE_CANDIDATE": "true",
               "TAUCETI_CI_EXECUTION_REPOSITORY": json.dumps(policy().execution.record())}
        sha = "a" * 40
        client = github_api.GitHub(source_status_target=("team/Execution", sha))
        response = subprocess.CompletedProcess([], 0, 'HTTP/2.0 201 Created\r\n\r\n{}', '')
        with patch.dict(os.environ, env), patch.object(github_api.subprocess, "run", return_value=response) as child:
            client.request("POST", "repos/team/Execution/statuses/" + sha, {"context": "build", "state": "success"})
            self.assertEqual(child.call_args.kwargs["env"]["GH_HOST"], "github.com")
            for path, body in (
                ("repos/team/Execution/statuses/" + "b" * 40, {"context": "build"}),
                ("repos/team/Math/statuses/" + sha, {"context": "build"}),
                ("repos/team/Execution/statuses/" + sha, {"context": "scope"}),
                ("repos/team/Execution/issues/17/comments", {"body": "unexpected"}),
            ):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    client.request("POST", path, body)
            self.assertEqual(child.call_count, 1)

    def test_github_source_metadata_and_status_requests_are_refused_before_credentials(self):
        env = {
            "TAUCETI_SOURCE_CANDIDATE": "true",
            "TAUCETI_CI_GITHUB_READ_REPOSITORIES": json.dumps(
                ["team/Execution", "team/Tools", "leanprover-community/mathlib4"]
            ),
            "TAUCETI_CI_EXECUTION_REPOSITORY": json.dumps(policy().execution.record()),
        }
        with (
            patch.dict(os.environ, env),
            patch.object(github_api.GitHub, "_credential", side_effect=AssertionError("must not choose credentials")),
        ):
            for method, path in (
                ("GET", "repos/team/Execution/pulls/17"),
                ("POST", "repos/team/Execution/statuses/" + "a" * 40),
                ("GET", "repos/team/Math/pulls/17"),
                ("POST", "graphql"),
            ):
                with self.subTest(method=method, path=path), self.assertRaises(ValueError):
                    github_api.GitHub().request(method, path)

    def test_execution_read_is_explicitly_bound_to_github_despite_ambient_host(self):
        env = {
            "TAUCETI_SOURCE_CANDIDATE": "true",
            "GH_HOST": "source.example",
            "TAUCETI_CI_GITHUB_READ_REPOSITORIES": json.dumps(["team/Execution"]),
            "TAUCETI_CI_EXECUTION_REPOSITORY": json.dumps(policy().execution.record()),
        }
        response = subprocess.CompletedProcess([], 0, "HTTP/2.0 200 OK\r\nContent-Type: application/json\r\n\r\n{}", "")
        with patch.dict(os.environ, env), patch.object(github_api.subprocess, "run", return_value=response) as child:
            self.assertEqual(github_api.GitHub().request("GET", "repos/team/Execution/actions/runs/101"), {})
        self.assertIn("--hostname", child.call_args.args[0])
        self.assertEqual(child.call_args.kwargs["env"]["GH_HOST"], "github.com")


class ShippedWorkflow(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parents[1]
        self.value = yaml.safe_load((self.root / ".github/workflows/pr-build.yml").read_text())

    def step(self, name, *, job="sandboxed-build"):
        return next(step for step in self.value["jobs"][job]["steps"] if step.get("name") == name)

    def test_source_candidate_preserves_trusted_routing_and_repair_cache_restore(self):
        job = self.value["jobs"]["sandboxed-build"]
        self.assertIn("inputs.source_candidate_runner", job["runs-on"])
        self.assertNotIn("client_payload", job["runs-on"])
        step = self.step("Restore source candidate repair outputs")
        self.assertIn("env.SOURCE_CANDIDATE == 'true'", step["if"])
        self.assertEqual(step["env"]["REPAIR_HEAD"], "${{ steps.pr.outputs.sha }}")
        self.assertEqual(step["env"]["REPAIR_BASE"], "${{ steps.pr.outputs.base_sha }}")
        self.assertNotIn("TOKEN", str(step["env"]))
        steps = job["steps"]
        self.assertLess(steps.index(step), next(i for i,s in enumerate(steps) if s.get("id") == "build"))
        self.assertIn('repair-cache-get.sh pr "$REPAIR_HEAD" "$REPAIR_BASE"', step["run"])

    def test_staging_never_reuses_a_previous_attempts_tree(self):
        # The kept-tree steps (Tools #311, 20 Nov 2026) never activated: renaming the kept build out
        # of the disk's mount into the bind-mounted pr/.lake fails with EXDEV, yet the base cache fetch
        # was skipped. Every staging attempt now restores and builds in a fresh pr/.lake.
        text = (self.root / ".github/workflows/pr-build.yml").read_text()
        for marker in ("warm_tree.py", "WARM_TREE", "WARM_VOLUME", "WARM_ACTIVE"):
            self.assertNotIn(marker, text)
        fetch = self.step("Fetch ${{ inputs.lean_root }}'s own oleans from the Lake cache (network, no token; no PR code)")
        self.assertEqual(fetch["if"], "${{ env.INFRA != '1' && env.TAUCETI_CACHE_ENABLED == '1' }}")

    def test_source_publication_and_finalizer_use_separate_trusted_control_capacity(self):
        control = ("${{ inputs.source_candidate_enabled && fromJSON(inputs.source_candidate_control_runner) || "
                   "inputs.fleet_routing && (github.event_name == 'repository_dispatch' && "
                   "(github.event.action == 'tauceti-bors-staging' || github.event.action == 'tauceti-bors-attested')) "
                   "&& fromJSON(inputs.control_runner) || 'ubuntu-24.04' }}")
        jobs = self.value["jobs"]
        self.assertEqual(jobs["finalize-merge-group-build"]["runs-on"], control)
        publisher = jobs["publish-merge-group-cache"]
        self.assertEqual(publisher["with"]["source_candidate_control_runner"],
                         "${{ inputs.source_candidate_control_runner }}")
        workflow = yaml.safe_load((self.root / ".github/workflows/publish-lake-cache.yml").read_text())
        self.assertEqual(workflow["jobs"]["publish"]["runs-on"], control)
        self.assertNotIn("client_payload", control)
        # The control jobs may run concurrently; neither is routed back onto the
        # one compiler slot, which would let the finalizer wait on its own queue.
        self.assertNotIn("inputs.source_candidate_runner", control)
        finalizer = self.step("Produce the source execution result", job="finalize-merge-group-build")
        self.assertEqual(finalizer["env"]["CI_SOURCE_PUBLISHER_RUNNER"],
                         "${{ inputs.source_candidate_control_runner }}")
        credentials = self.step("Select CI API credentials", job="finalize-merge-group-build")
        self.assertEqual(credentials["with"]["status-app-id"], "${{ secrets.CI_STATUS_APP_ID }}")
        self.assertEqual(credentials["if"], "${{ env.SOURCE_CANDIDATE != 'true' || inputs.source_candidate_github_statuses }}")
        self.assertIn("--publish-statuses", finalizer["run"])
        self.assertFalse(self.value[True]["workflow_call"]["inputs"]["source_candidate_github_statuses"]["default"])
        builder_credentials = self.step("Select CI API credentials")
        self.assertIn("env.SOURCE_CANDIDATE != 'true'", builder_credentials["with"]["status-app-id"])

    def test_cache_staging_is_skipped_only_for_per_pr_source_requests(self):
        step = self.step("Configure the Lake artifact cache (no-op unless the public endpoints are set)")
        shell = step["run"]
        self.assertNotIn("${{", shell)
        endpoints = {
            "PUBLIC_ARTIFACT_ENDPOINT": "https://cache.example/a",
            "PUBLIC_REVISION_ENDPOINT": "https://cache.example/r",
            "S3_ARTIFACT_ENDPOINT": "https://upload.example/a",
            "S3_REVISION_ENDPOINT": "https://upload.example/r",
        }
        source = {
            "SOURCE_CANDIDATE": "true",
            "TAUCETI_CACHE_ARTIFACT_URL": endpoints["PUBLIC_ARTIFACT_ENDPOINT"],
            "TAUCETI_CACHE_REVISION_URL": endpoints["PUBLIC_REVISION_ENDPOINT"],
        }
        cases = (
            # Merge-group and Bors runs never see the source-only variables.
            ({}, True),
            ({**source, "CI_SOURCE_REQUIRE_PUBLICATION": "true", "CI_SOURCE_STAGE_CACHE": "true"}, True),
            ({**source, "CI_SOURCE_REQUIRE_PUBLICATION": "false", "CI_SOURCE_STAGE_CACHE": "true"}, True),
            ({**source, "CI_SOURCE_REQUIRE_PUBLICATION": "false", "CI_SOURCE_STAGE_CACHE": "false"}, False),
        )
        for extra, staged in cases:
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as directory:
                github_env = Path(directory) / "env"
                github_env.touch()
                env = {
                    key: value
                    for key, value in os.environ.items()
                    if not key.startswith(("CI_SOURCE_", "SOURCE_CANDIDATE", "TAUCETI_CACHE_"))
                }
                env.update(endpoints, **extra, GITHUB_ENV=str(github_env), IS_BATCH="true", LEAN_ROOT="Math")
                child = subprocess.run(
                    ["bash", "-euo", "pipefail", "-c", shell], cwd=directory, env=env, capture_output=True, text=True
                )
                self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
                self.assertEqual("STAGE_LAKE_CACHE=1" in github_env.read_text().splitlines(), staged)

    def test_source_identity_shell_executes_ingress_and_never_the_legacy_helpers(self):
        shell = self.step("Resolve PR head")["run"]
        # Non-source expressions are irrelevant in the selected branch. If the
        # source branch accidentally falls through, the failing stubs expose it.
        self.assertNotIn("${{", shell)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "tauceti_tools"
            package.mkdir()
            (package / "__init__.py").touch()
            (package / "ci_candidate_workflow.py").write_text(
                "import json,sys\nfrom pathlib import Path\n"
                "assert sys.argv[1]=='resolve'\n"
                "assert sys.argv[sys.argv.index('--policy')+1]=='gate/.tauceti/ci-source.json'\n"
                "assert sys.argv[sys.argv.index('--configuration')+1]=='gate/tauceti.toml'\n"
                "Path('source-called.json').write_text(json.dumps(sys.argv))\n"
            )
            env = dict(
                os.environ,
                SOURCE_CANDIDATE="true",
                LEAN_ROOT="Math",
                ROADMAP_DIR="MathRoadmap",
                RUNNER_TEMP=str(root),
                GITHUB_OUTPUT=str(root / "out"),
                GITHUB_ENV=str(root / "env"),
                PYTHONPATH=str(root),
            )
            child = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", shell], cwd=root, env=env, capture_output=True, text=True
            )
            self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
            self.assertTrue((root / "source-called.json").is_file())

    def test_source_executable_pin_mode_is_a_decided_rejection_even_with_unchanged_blob(self):
        shell = self.step("Scope guard — allow ${{ inputs.lean_root }} sources and validated pins")["run"]
        shell = shell[shell.index("pins_changed=0") : shell.index('if [ "$pins_changed" = "1" ]')]
        self.assertNotIn("${{", shell)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "gate/scripts").mkdir(parents=True)
            (root / "gate/scripts/ci_git.py").write_text(
                "import os,sys\n"
                "mode=os.environ['PIN_MODE'] if sys.argv[sys.argv.index('--commit')+1]=='head' else '100644'\n"
                "print(mode+' blob '+('a'*40))\n"
            )
            for mode in ("100644", "100755", "120000"):
                with self.subTest(mode=mode):
                    output = root / "env"
                    output.write_text("")
                    child = subprocess.run(
                        ["bash", "-euo", "pipefail", "-c", "pins_known=1\n" + shell],
                        cwd=root,
                        env=dict(os.environ, SOURCE_CANDIDATE="true", PIN_MODE=mode, GITHUB_ENV=str(output),
                                 SCOPE_MERGEBASE="base", SCOPE_HEAD="head"),
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
                    if mode == "100644":
                        self.assertEqual(output.read_text(), "PINS_KNOWN=1\n")
                    else:
                        self.assertEqual(output.read_text(), "CONFIG_BAD=1\nINFRA=1\nCONFIG_BAD=1\nINFRA=1\n")

    def test_source_result_reporting_records_verdicts_without_github_status_writes(self):
        shell = self.step("Report build and bump-guard statuses to the PR head commit")["run"]
        start = shell.index("post_status() {")
        end = shell.index("\n          }", start) if "\n          }" in shell[start:] else shell.index("\n}", start)
        function = shell[start:end] + "\n}\npost_status scope success approved\n"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "outputs"
            child = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", function],
                cwd=root,
                env=dict(
                    os.environ,
                    SOURCE_CANDIDATE="true",
                    SCOPE_OK="1",
                    SOURCE_SIZE_POLICY_COMPLETE="1",
                    GITHUB_OUTPUT=str(output),
                ),
                capture_output=True,
                text=True,
            )
            self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
            self.assertEqual(output.read_text(), "scope-state=success\n")

    def test_source_restricted_paths_cannot_inherit_a_legacy_bors_waiver(self):
        shell = self.step("Report build and bump-guard statuses to the PR head commit")["run"]
        self.assertNotIn("${{", shell)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "gate/scripts").mkdir(parents=True)
            (root / "gate/scripts/prepare_pr_integration.py").touch()
            output = root / "outputs"
            env = dict(
                os.environ,
                SOURCE_CANDIDATE="true",
                MERGE_BACKEND="bors",
                IS_BATCH="true",
                OUT_OF_SCOPE="1",
                SCOPE_OK="1",
                SOURCE_SIZE_POLICY_COMPLETE="1",
                PINS_KNOWN="1",
                LEAN_ROOT="Math",
                STATUS_SHA="", STATUS_PR="", STATUS_BASE_REF="",
                SOURCE_FETCH_OUTCOME="", IMPORT_HEADERS_OUTCOME="", DOT_NOTATION_OUTCOME="",
                SANDBOX_BUILD_OUTCOME="success", BUILD_OUTCOME="success",
                SHIM_COVERAGE_OUTCOME="", SHIM_EXPIRY_OUTCOME="",
                RAW_HEAD="a" * 40,
                CAPTURED_BASE="b" * 40,
                CANDIDATE_MODE="frozen-candidate",
                TESTED_SHA="a" * 40,
                TESTED_TREE="c" * 40,
                RUNNER_TEMP=str(root),
                GITHUB_OUTPUT=str(output),
            )
            child = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", shell], cwd=root, env=env, capture_output=True, text=True
            )
            self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
            # Restricted paths with no recorded refusal (member-policy unfinished) are retried.
            self.assertIn("scope-state=infrastructure\n", output.read_text())
            for flag, state in (("SOURCE_SCOPE_REFUSED", "failure"), ("SOURCE_SCOPE_APPROVED", "success")):
                output.unlink()
                child = subprocess.run(
                    ["bash", "-euo", "pipefail", "-c", shell], cwd=root, env={**env, flag: "1"},
                    capture_output=True, text=True,
                )
                self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
                self.assertIn(f"scope-state={state}\n", output.read_text())

    def test_source_scope_reports_its_own_policy_independently_of_publication_outages(self):
        shell = self.step("Report build and bump-guard statuses to the PR head commit")["run"]
        start = shell.index("post_status() {")
        function = shell[start : shell.index("\n}", start)] + '\n}\npost_status scope failure "unrelated outage"\n'
        cases = [
            ({"INFRA": "1"}, "success"),
            ({"SCOPE_OK": ""}, "infrastructure"),
            ({"SOURCE_SIZE_POLICY_COMPLETE": ""}, "infrastructure"),
            ({"TOO_LARGE": "1"}, "failure"),
            ({"SOURCE_MEMBER_POLICY_REJECTED": "1"}, "failure"),
            ({"SOURCE_SCOPE_DIFF_UNKNOWN": "1"}, "infrastructure"),
            ({"SOURCE_EMPTY_DIFF": "1", "SOURCE_SIZE_POLICY_COMPLETE": ""}, "failure"),
        ]
        for flags, expected in cases:
            with self.subTest(flags=flags), tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "output"
                env = dict(
                    os.environ,
                    SOURCE_CANDIDATE="true",
                    SCOPE_OK="1",
                    SOURCE_SIZE_POLICY_COMPLETE="1",
                    GITHUB_OUTPUT=str(output),
                )
                env.update(flags)
                child = subprocess.run(
                    ["bash", "-euo", "pipefail", "-c", function], env=env, capture_output=True, text=True
                )
                self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
                self.assertEqual(
                    output.read_text(),
                    ("source-scope-rejected=1\n" if expected == "failure" else "") + f"scope-state={expected}\n",
                )

    def test_native_secret_is_only_in_explicit_source_read_steps(self):
        jobs = self.value["jobs"]
        for job in jobs.values():
            if "steps" not in job:
                continue
            for step in job["steps"]:
                serialized = json.dumps(step.get("env", {}))
                if "secrets.CI_SOURCE_READ_TOKEN" in serialized:
                    self.assertIn(
                        step["name"],
                        {
                            "Resolve PR head",
                            "Fetch complete immutable source histories",
                        },
                    )
                if step.get("id") == "build":
                    self.assertNotIn("CI_SOURCE_READ_TOKEN", serialized + step["run"])
        publisher = yaml.safe_load((self.root / ".github/workflows/publish-lake-cache.yml").read_text())
        steps = publisher["jobs"]["publish"]["steps"]
        self.assertTrue(
            next(s for s in steps if s.get("name") == "Check out the immutable toolchain pin")["if"].find(
                "!inputs.source_candidate_enabled"
            )
            >= 0
        )
        self.assertEqual(
            [s["name"] for s in steps if "secrets.CI_SOURCE_READ_TOKEN" in json.dumps(s.get("env", {}))],
            ["Read the source candidate's immutable toolchain pin"],
        )


if __name__ == "__main__":
    unittest.main()
