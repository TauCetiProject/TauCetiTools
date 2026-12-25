"""Exercise installed maintenance recovery entrypoints in CI."""
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class MaintenanceScriptTests(unittest.TestCase):
    def test_self_tested_priority_and_checkpoint_regressions(self):
        for name, cases in (("test_batch.py", ["ResumeTests", "ProvenanceTests"]),
                            ("test_priority.py", [])):
            result = subprocess.run([sys.executable, str(ROOT / "tauceti_tools/assets/scripts/pr_status" / name), *cases],
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_recovery_regressions(self):
        for script in ("test_maintenance_builds.py",):
            with self.subTest(script=script):
                result = subprocess.run([sys.executable, str(ROOT / "tauceti_tools/assets/scripts" / script)],
                                        capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_shared_readiness_and_incremental_discovery_contracts(self):
        for script in ('test_shared.py', 'test_discovery.py', 'test_transport.py'):
            with self.subTest(script=script):
                # test_transport.py runs real git: about 3 s on Linux, over 30 s on macOS.
                result = subprocess.run([sys.executable, str(ROOT/'tauceti_tools/assets/scripts/pr_status'/script)],
                                        capture_output=True, text=True, timeout=180)
                self.assertEqual(result.returncode, 0, result.stdout+result.stderr)

    def test_dispatched_build_discovery_regressions(self):
        result = subprocess.run([
            sys.executable, str(ROOT / "tauceti_tools/assets/scripts/pr_status/test_batch.py"),
            "WorkflowRunTests",
            "ResumeTests.test_dispatched_builds_recheck_prs_without_trusting_the_workflow_head",
        ], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
