"""partial_outputs_map.py: the output map of a build that stopped before Lake wrote one.

A module is listed only when its trace, its packed archive and the cache's copy of that archive
belong together, so a failed build never publishes an archive under another build's input hash.
"""

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "tauceti_tools/assets/scripts/partial_outputs_map.py"
spec = importlib.util.spec_from_file_location("partial_outputs_map", SCRIPT)
partial = importlib.util.module_from_spec(spec)
spec.loader.exec_module(partial)


class PartialMap(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name)
        self.lib = self.project / ".lake/build/lib/lean"
        self.ir = self.project / ".lake/build/ir"
        self.artifacts = self.project / ".lake/cache/artifacts"
        for directory in (self.lib, self.ir, self.artifacts):
            directory.mkdir(parents=True)
        self.addCleanup(os.environ.pop, "LAKE_CACHE_DIR", None)
        os.environ.pop("LAKE_CACHE_DIR", None)

    def module(self, stem, dep, archive, *, packed=True, cached=True, archive_age=0):
        trace = self.lib / f"{stem}.trace"
        trace.parent.mkdir(parents=True, exist_ok=True)
        trace.write_text(json.dumps({"depHash": dep, "outputs": {}}))
        os.utime(trace, ns=(10**18, 10**18))
        if packed:
            ltar = self.ir / f"{stem}.ltar"
            ltar.parent.mkdir(parents=True, exist_ok=True)
            ltar.write_bytes(b"archive")
            when = 10**18 - archive_age
            os.utime(ltar, ns=(when, when))
            (self.ir / f"{stem}.ltar.hash").write_text(archive)
        if cached:
            (self.artifacts / f"{archive}.ltar").write_bytes(b"archive")

    def write(self):
        out = self.project / "out.jsonl"
        self.assertEqual(partial.main([str(self.project), str(out)]), 0)
        return out.read_text().splitlines()

    def test_maps_each_finished_module_as_lake_does(self):
        # Pairs and line format as `lake build --rehash -o` wrote them for a probe project (v4.37.0-rc1).
        self.module("Probe/M1", "d362e5fca3dda863", "531715cc8a94edc5")
        self.module("Probe/M2", "12cb90cc8fcad2d4", "fedc2a2ff99fbf54")
        self.assertEqual(self.write(), [
            '"2026-03-17"',
            '["12cb90cc8fcad2d4","fedc2a2ff99fbf54.ltar"]',
            '["d362e5fca3dda863","531715cc8a94edc5.ltar"]',
        ])

    def test_unpacked_uncached_stale_and_malformed_modules_are_left_out(self):
        self.module("A", "aaaaaaaaaaaaaaaa", "1111111111111111", packed=False)  # rebuilt, not packed yet
        self.module("B", "bbbbbbbbbbbbbbbb", "2222222222222222", cached=False)
        self.module("C", "cccccccccccccccc", "3333333333333333", archive_age=10**9)  # older than its trace
        self.module("D", "not-a-hash", "4444444444444444")
        self.module("E", "eeeeeeeeeeeeeeee", "short")
        self.module("F", "ffffffffffffffff", "6666666666666666")
        (self.lib / "G.trace").write_text("{")
        self.assertEqual(self.write()[1:], ['["ffffffffffffffff","6666666666666666.ltar"]'])

    def test_a_symlinked_archive_is_not_trusted(self):
        self.module("A", "aaaaaaaaaaaaaaaa", "1111111111111111")
        (self.artifacts / "1111111111111111.ltar").unlink()
        (self.artifacts / "1111111111111111.ltar").symlink_to(self.project / "elsewhere")
        self.assertEqual(self.write()[1:], [])

    def test_the_header_follows_the_cache_s_own_maps(self):
        revisions = self.project / ".lake/cache/revisions/TauCeti"
        revisions.mkdir(parents=True)
        (revisions / ("a" * 40 + ".jsonl")).write_text('"2027-01-01"\n')
        self.assertEqual(self.write()[0], '"2027-01-01"')
        (revisions / ("a" * 40 + ".jsonl")).write_text("not json\n")
        self.assertEqual(self.write()[0], partial.DEFAULT_HEADER)


if __name__ == "__main__":
    unittest.main()
