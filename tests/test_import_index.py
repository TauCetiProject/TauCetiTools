"""Import hints affect only which live test merges the bounded sweep reads."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

scripts = Path(__file__).resolve().parents[1] / "tauceti_tools/assets/scripts"
sys.path[:0] = [str(scripts / "pr_status"), str(scripts)]
import import_index  # noqa: E402
import stale_imports  # noqa: E402


class IndexTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.index = Path(tmp.name) / "index"
        self.event = Path(tmp.name) / "event"
        self.event.write_text(json.dumps({"ref": "refs/heads/main", "before": "a" * 40, "after": "b" * 40}))
        env = patch.dict(os.environ, STALE_IMPORT_INDEX=str(self.index), GITHUB_EVENT_NAME="push",
                         GITHUB_EVENT_PATH=str(self.event), GH_TOKEN="write", STALE_IMPORT_READ_TOKEN="read")
        env.start()
        self.addCleanup(env.stop)
        compare = patch.object(import_index.subprocess, "run")
        self.compare = compare.start()
        self.addCleanup(compare.stop)
        self.compare.return_value.stdout = b'["TauCeti/Old.lean"]'
        self.rows = [{"number": i, "head_oid": f"{i:040x}"} for i in range(1, 257)]
        self.target = self.rows[-1]

    def scan(self, headers):
        batch = [([(self.target, [("TauCeti/Changed.lean", "oid")])], ["oid"])]
        with patch.object(stale_imports, "source_batches", return_value=batch), \
                patch.object(stale_imports, "fetch_headers", return_value=headers), \
                patch.object(stale_imports, "find_gaps", return_value=[]) as check:
            self.assertEqual(stale_imports.scan_rows(None, None, [self.target]), {})
            check.assert_called_once()

    def test_removed_module_jumps_the_queue_only_for_matching_head(self):
        self.scan({"oid": ("TauCeti.Old",)})
        self.assertNotIn("TauCeti.Old", self.index.read_text())
        self.assertEqual(import_index.select(self.rows, 0)[0], self.target)
        self.compare.assert_called_once()
        args, kwargs = self.compare.call_args
        self.assertIn("previous_filename", args[0][-1])
        self.assertEqual(args[0][2], "repos/taucetiproject/tauceti/compare/" + "a" * 40 + "..." + "b" * 40 + "?per_page=1")
        self.assertEqual(kwargs["env"]["GH_TOKEN"], "read")
        self.assertEqual(os.environ["GH_TOKEN"], "write")
        self.target["head_oid"] = "a" * 40
        self.assertEqual(import_index.select(self.rows, 0), self.rows[:128])

    def test_failed_checks_stay_pending_across_scheduled_runs(self):
        self.scan({"oid": ("TauCeti.Old",)})
        import_index.select(self.rows, 0)
        os.environ["GITHUB_EVENT_NAME"] = "schedule"
        self.scan({})
        self.assertEqual(import_index.select(self.rows, 0)[0], self.target)
        self.scan({"oid": ("TauCeti.New",)})
        self.assertEqual(import_index.select(self.rows, 0), self.rows[:128])

    def test_unknown_head_keeps_pending_hint_without_ever_being_selected(self):
        self.scan({"oid": ("TauCeti.Old",)})
        self.assertEqual(import_index.select([], 1, opened=self.rows), [])
        os.environ["GITHUB_EVENT_NAME"] = "schedule"
        self.assertNotIn(self.target, import_index.select(self.rows[:-1], 3, opened=self.rows))
        self.assertEqual(import_index.select(self.rows, 4, opened=self.rows)[0], self.target)
        import_index.select([], 5, opened=self.rows[:-1])
        self.assertNotIn(str(self.target["number"]), json.loads(self.index.read_text()))

    def test_cancelled_runs_do_not_skip_windows_and_retries_replay(self):
        first = import_index.select(self.rows, 2)
        self.assertEqual(first, stale_imports.window(self.rows, 2))
        self.scan({"oid": ("TauCeti.New",)})
        self.assertEqual(import_index.select(self.rows, 2), first)
        self.assertEqual(import_index.select([], 3, opened=self.rows), [])
        self.assertEqual(import_index.select(self.rows, 6), stale_imports.window(self.rows, 3))
        self.assertEqual(import_index.select(self.rows, 8), stale_imports.window(self.rows, 4))

    def test_failed_writes_and_stale_restores_cannot_freeze_rotation(self):
        rows = [{"number": i} for i in range(384)]
        old = json.dumps({"_cursor": [0, 0]})
        self.index.write_text(old)
        with patch.object(import_index.tempfile, "NamedTemporaryFile", side_effect=PermissionError):
            for run in range(1, 7):
                self.assertEqual(import_index.select(rows, run), stale_imports.window(rows, run))
        for run in range(9, 15):
            self.index.write_text(old)
            self.assertEqual(import_index.select(rows, run), stale_imports.window(rows, run))

    def test_main_push_only_and_no_new_module_match(self):
        self.scan({"oid": ("TauCeti.New",)})
        self.assertEqual(import_index.select(self.rows, 0), self.rows[:128])
        self.scan({"oid": ("TauCeti.Old",)})
        self.event.write_text(self.event.read_text().replace("heads/main", "heads/topic"))
        self.assertEqual(import_index.select(self.rows, 0), self.rows[:128])

    def test_flood_still_serves_regular_and_deferred_rows(self):
        import_index.record([(r, [import_index.digest("TauCeti/Old.lean")]) for r in self.rows[-100:]])
        first = import_index.select(self.rows, 0)
        self.assertEqual(len({r["number"] for r in first}), 128)
        self.assertEqual(first[1], self.rows[0])
        self.assertEqual(sum(r in self.rows[-100:] for r in first), 32)
        os.environ["GITHUB_EVENT_NAME"] = "schedule"
        import_index.select(self.rows, 1)
        later = import_index.select(self.rows, 2)
        self.assertEqual(later[1], self.rows[1])
        self.assertTrue(any(r not in first and r in self.rows[-100:] for r in later))

    def test_compare_failure_or_no_read_token_keeps_regular_window(self):
        self.scan({"oid": ("TauCeti.Old",)})
        self.compare.side_effect = subprocess.TimeoutExpired("gh", 15)
        self.assertEqual(import_index.select(self.rows, 0), self.rows[:128])
        os.environ.pop("STALE_IMPORT_READ_TOKEN")
        self.assertEqual(import_index.select(self.rows, 0), self.rows[:128])
        self.compare.assert_called_once()

    def test_corrupt_index_or_event_cannot_supply_a_row(self):
        for value in (b"[", b"[]", b'{"999":[["a"],[{}],true]}', b"\xff", b'{"_cursor":[false,1]}'):
            self.index.write_bytes(value)
            self.assertEqual(import_index.select(self.rows, 0), self.rows[:128])
        self.scan({"oid": ("TauCeti.Old",)})
        self.event.write_text('{"ref":"refs/heads/main","commits":[null,{"removed":[1,{}]}]}')
        self.assertEqual(import_index.select(self.rows, 0), self.rows[:128])
        with patch.object(import_index, "MAX_BYTES", 1):
            self.assertEqual(import_index.select(self.rows, 0), self.rows[:128])

    def test_unavailable_directory_and_disabled_index_preserve_live_checks(self):
        os.environ["STALE_IMPORT_INDEX"] = str(self.index / "missing")
        self.scan({"oid": ("TauCeti.Old",)})
        os.environ.pop("STALE_IMPORT_INDEX")
        self.assertEqual(import_index.select(self.rows, 0), self.rows[:128])
        self.scan({"oid": ("TauCeti.Old",)})
