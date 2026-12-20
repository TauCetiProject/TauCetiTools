"""Stock Lake restoration from a private artifact cache keeps current inputs authoritative.

Every TauCeti build restores its cache with stock Lake. These fixtures check the behaviour the
sandboxed build relies on: a cached revision replays without compiling, `--no-build` exits 3 when
a changed source needs building (attested landings depend on that), an import of a deleted module
fails even though its old archive is cached, and with two revisions cached Lake picks the archive
matching the current sources. Run with `--integration` and the pinned Lake on PATH.
"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

INTEGRATION = "--integration" in sys.argv
if INTEGRATION:
    sys.argv.remove("--integration")


@unittest.skipUnless(INTEGRATION, "pass --integration with the pinned Lake installed")
class StockLakeTests(unittest.TestCase):
    def setUp(self):
        self.lake = shutil.which("lake")
        tmp = tempfile.TemporaryDirectory(prefix="stock-lake-restore-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def project(self, name):
        path = self.root / name
        path.mkdir()
        (path / "lean-toolchain").write_text(os.environ.get("ELAN_TOOLCHAIN", "leanprover/lean4:v4.37.0-rc1") + "\n")
        (path / "lakefile.toml").write_text(
            'name = "TauCeti"\nplatformIndependent = true\ndefaultTargets = ["TauCeti"]\n'
            '[[lean_lib]]\nname = "TauCeti"\nglobs = ["TauCeti.*"]\n')
        (path / "TauCeti").mkdir()
        for file, text in {"TauCeti.lean": "module\n",
                           "TauCeti/A.lean": "module\npublic def a : Nat := 42\n",
                           "TauCeti/B.lean": "module\npublic import TauCeti.A\npublic def b := a + 1\n",
                           "TauCeti/C.lean": "module\npublic def c : Nat := 7\n"}.items():
            (path / file).write_text(text)
        return path

    def run_lake(self, path, *args, expected=0):
        env = {**os.environ, "LAKE_CACHE_DIR": str(path / ".lake/cache"),
               "LAKE_ARTIFACT_CACHE": "true", "LAKE_RESTORE_ARTIFACTS": "true",
               "LAKE_NO_CACHE": "true"}
        result = subprocess.run([self.lake, *args], cwd=path, env=env,
                                text=True, capture_output=True, timeout=120)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def stage(self, producer, name):
        self.run_lake(producer, "build", "--iofail", "--rehash", "-o", ".lake/map.jsonl")
        self.run_lake(producer, "cache", "stage", ".lake/map.jsonl", str(self.root / name))
        return self.root / name

    def test_restoration_follows_the_current_sources(self):
        producer = self.project("producer")
        staging = self.stage(producer, "staging")

        replay = self.project("replay")
        self.run_lake(replay, "cache", "unstage", str(staging))
        log = self.run_lake(replay, "build", "--iofail")
        self.assertNotIn("Built TauCeti", log)

        changed = self.project("changed")
        self.run_lake(changed, "cache", "unstage", str(staging))
        (changed / "TauCeti/A.lean").write_text("module\npublic def a : Int := 43\n")
        (changed / "TauCeti/C.lean").unlink()
        (changed / "TauCeti/D.lean").write_text("module\npublic def d : Nat := 8\n")
        self.run_lake(changed, "build", "--no-build", expected=3)
        log = self.run_lake(changed, "build", "--iofail")
        for module in ("A", "B", "D"):
            self.assertIn(f"Built TauCeti.{module}", log)
        self.assertFalse((changed / ".lake/build/lib/lean/TauCeti/C.olean").exists())

        # A stale archive for a deleted source must not make a broken import pass.
        deleted = self.project("deleted-import")
        self.run_lake(deleted, "cache", "unstage", str(staging))
        (deleted / "TauCeti/C.lean").unlink()
        (deleted / "TauCeti/B.lean").write_text("module\npublic import TauCeti.C\npublic def b := c + 1\n")
        self.run_lake(deleted, "build", "--iofail", expected=1)

        # Repair caches hold several revisions; Lake restores the one matching the sources.
        (producer / "TauCeti/A.lean").write_text("module\npublic def a : Int := 43\n")
        new_staging = self.stage(producer, "new-staging")
        expected = (producer / ".lake/map.jsonl").read_text().splitlines()
        history = self.project("history")
        (history / "TauCeti/A.lean").write_text("module\npublic def a : Int := 43\n")
        self.run_lake(history, "cache", "unstage", str(staging))
        self.run_lake(history, "cache", "unstage", str(new_staging))
        log = self.run_lake(history, "build", "--iofail", "--rehash", "-o", ".lake/map.jsonl")
        self.assertNotIn("Built TauCeti", log)
        lines = (history / ".lake/map.jsonl").read_text().splitlines()
        self.assertEqual(dict(map(json.loads, lines[1:])), dict(map(json.loads, expected[1:])))


if __name__ == "__main__":
    unittest.main()
