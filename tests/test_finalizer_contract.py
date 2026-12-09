"""Run finalizer and publisher contracts against the shipped workflow."""
import importlib.util
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = tempfile.TemporaryDirectory(prefix="installed-finalizer-")
project = Path(FIXTURE.name)
(project / "scripts").mkdir()
(project / ".github/workflows").mkdir(parents=True)
for workflow in ("pr-build.yml", "publish-lake-cache.yml"):
    shutil.copyfile(ROOT / ".github/workflows" / workflow, project / ".github/workflows" / workflow)
source = ROOT / "tauceti_tools/assets/scripts"
shutil.copyfile(source / "test_finalize_batch.py", project / "scripts/test_finalize_batch.py")
sys.path.insert(0, str(source))
spec = importlib.util.spec_from_file_location("installed_finalizer_tests", project / "scripts/test_finalize_batch.py")
contracts = importlib.util.module_from_spec(spec)
spec.loader.exec_module(contracts)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([
        loader.loadTestsFromTestCase(contracts.FinalizerTests),
        loader.loadTestsFromTestCase(PublicationGate),
    ])


class PublicationGate(unittest.TestCase):
    def test_staged_cache_publication_survives_check_and_reporting_failure(self):
        # A queue batch publishes whenever it staged its outputs, even when status reporting failed:
        # only `build` lets a candidate land. Staging itself requires every sandboxed phase to pass
        # (test_failed_checks_stage_nothing).
        jobs = yaml.safe_load((ROOT / ".github/workflows/pr-build.yml").read_text())["jobs"]
        public = jobs["publish-merge-group-cache"]["if"]
        unaudited = jobs["publish-unaudited-candidate-cache"]["if"]
        for cancelled, staged, audited, required, expected_public, expected_unaudited in (
            (False, "true", "true", "true", True, False),
            (False, "true", "false", "true", False, True),
            (False, "false", "true", "true", False, False),
            (False, "", "", "true", False, False),
            (False, "true", "true", "false", False, False),
            (False, "true", "false", "false", False, False),
            (False, "true", "", "true", False, False),
            (True, "true", "true", "true", False, False),
            (True, "true", "false", "true", False, False),
        ):
            for gate, expected in ((public, expected_public), (unaudited, expected_unaudited)):
                with self.subTest(gate=gate, cancelled=cancelled, staged=staged, audited=audited, required=required):
                    expression = gate.removeprefix("${{").removesuffix("}}")
                    for key, value in {
                        "cancelled()": cancelled,
                        "needs.sandboxed-build.outputs.cache-staged": staged,
                        "needs.sandboxed-build.outputs.cache-audited": audited,
                        "needs.sandboxed-build.outputs.publication-required": required,
                    }.items():
                        expression = expression.replace(key, repr(value))
                    expression = expression.replace("always()", "True").replace("&&", " and ").replace("!", " not ")
                    self.assertEqual(eval(expression.strip(), {"__builtins__": {}}), expected)

    def test_unaudited_publication_is_scoped_and_never_required(self):
        jobs = yaml.safe_load((ROOT / ".github/workflows/pr-build.yml").read_text())["jobs"]
        job = jobs["publish-unaudited-candidate-cache"]
        self.assertIs(job["with"]["unaudited"], True)
        self.assertIs(job["with"]["publication-required"], False)
        self.assertNotIn("trusted", job["with"])
        # A source-candidate staging run publishes through the same verified source path as its audited
        # outputs would (same inputs and secrets), only under the unaudited scope.
        merge_group = jobs["publish-merge-group-cache"]
        for key in ("source_candidate_enabled", "source_candidate_control_runner", "project_ref"):
            self.assertEqual(job["with"][key], merge_group["with"][key])
        self.assertEqual(job["secrets"], merge_group["secrets"])
        self.assertNotIn("unaudited", jobs["publish-merge-group-cache"]["with"])
        publisher = yaml.safe_load((ROOT / ".github/workflows/publish-lake-cache.yml").read_text())
        env = publisher["jobs"]["publish"]["env"]
        self.assertEqual(env["CACHE_SCOPE"],
                         "${{ inputs.unaudited && format('{0}-unaudited', github.repository) || github.repository }}")
        text = (ROOT / ".github/workflows/publish-lake-cache.yml").read_text()
        self.assertNotIn('--repo "$GITHUB_REPOSITORY"', text)
        self.assertEqual(text.count('--repo "$CACHE_SCOPE"'), 3)

    def test_publisher_downloads_fail_or_retry_a_stalled_part(self):
        # download-artifact v4.3.0 left a stalled part's promise unsettled, so Node exited 0 with
        # parts missing and the map check failed publication (run 48226188831, 9 Dec 2026). v6.0.0
        # rejects a stall after 30 seconds and retries that part.
        steps = yaml.safe_load((ROOT / ".github/workflows/publish-lake-cache.yml").read_text())["jobs"]["publish"]["steps"]
        downloads = [step for step in steps if step.get("uses", "").startswith("actions/download-artifact@")]
        self.assertEqual([step["name"] for step in downloads],
                         ["Download the staged oleans", "Download the staged oleans (parts)"])
        for step in downloads:
            self.assertEqual(step["uses"], "actions/download-artifact@018cc2cf5baa6db3ef3c5f8a56943fffe632ef53")
        parts = downloads[1]["with"]
        self.assertIs(parts["merge-multiple"], True)
        self.assertEqual(parts["pattern"], "${{ inputs.artifact-name }}-part-*")
        self.assertEqual(parts["path"], downloads[0]["with"]["path"])

    def test_only_staging_candidates_read_the_unaudited_scope(self):
        steps = yaml.safe_load((ROOT / ".github/workflows/pr-build.yml").read_text())["jobs"]["sandboxed-build"]["steps"]
        bors = next(step for step in steps if step.get("id") == "repair_cache")
        self.assertEqual(bors["env"]["REPAIR_UNAUDITED_OUTPUTS"], "${{ env.ATTESTED != 'true' && '1' || '0' }}")
        source = next(step for step in steps if step.get("name") == "Restore source candidate repair outputs")
        self.assertEqual(source["env"]["REPAIR_UNAUDITED_OUTPUTS"], "${{ env.STAGE_LAKE_CACHE == '1' && '1' || '0' }}")

    def test_failed_checks_stage_only_for_the_unaudited_scope(self):
        # Batch 506 attempt 339 published two corrupt archives after its audit driver crashed on them:
        # a failed audit or lint can mean a bad tree, so only a run whose every phase passed stages
        # as audited (the public cache). A bors staging run whose build phase passed (with its
        # output check) stages for the unaudited scope, so the repair and the next attempt reuse it.
        steps = yaml.safe_load((ROOT / ".github/workflows/pr-build.yml").read_text())["jobs"]["sandboxed-build"]["steps"]
        stage = next(step for step in steps if step.get("id") == "cache_stage")
        self.assertIn("steps.build.outcome == 'success' ||", stage["if"])
        self.assertIn("env.ATTESTED != 'true' && steps.sandbox_build.outcome == 'success' && steps.sandbox_finish.outcome == 'success'", stage["if"])
        # A failed build stages what it finished, through the `partial` phase, for the same scope.
        self.assertIn("env.ATTESTED != 'true' && steps.sandbox_partial.outcome == 'success'", stage["if"])
        # Only a run that stages its cache at all (STAGE_LAKE_CACHE: never a per-PR source request).
        self.assertIn("env.IS_BATCH == 'true' && env.STAGE_LAKE_CACHE == '1'", stage["if"])
        self.assertEqual(stage["env"]["AUDITED"], "${{ steps.build.outcome == 'success' && 'true' || 'false' }}")
        self.assertIn('audited=%s', stage["run"])
        build = next(step for step in steps if step.get("id") == "build")
        for phase in ("sandbox_build", "sandbox_audits", "sandbox_module_system", "sandbox_lint_env",
                      "sandbox_lint_style", "sandbox_finish"):
            self.assertIn(f"steps.{phase}.outcome == 'success'", build["if"])
        self.assertLess(steps.index(build), steps.index(stage))
