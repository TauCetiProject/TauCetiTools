import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tauceti_tools import owned_scratch

ROOT = Path(__file__).resolve().parents[1]


def age(path, seconds):
    past = time.time() - seconds
    os.utime(path, (past, past))


@unittest.skipUnless(os.name == "posix", "POSIX processes")
class OwnedScratchTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="owned-scratch-test-"))
        self.addCleanup(owned_scratch.remove_tree, self.root)
        patcher = patch.object(tempfile, "tempdir", str(self.root))
        patcher.start()
        self.addCleanup(patcher.stop)

    def dead_pid(self):
        process = subprocess.Popen([sys.executable, "-c", "pass"])
        process.wait()
        return process.pid

    def test_name_records_this_process_and_a_live_owner_is_kept(self):
        path = owned_scratch.mkdtemp("local-checks-")
        self.assertEqual(path.parent, self.root)
        namespace, pid, _start = path.name.removeprefix("local-checks-").split("-")[0].split(".")
        self.assertEqual(int(pid), os.getpid())
        self.assertEqual(int(namespace), owned_scratch._namespace())
        age(path, 3600)
        self.assertEqual(owned_scratch.sweep(), [])
        self.assertTrue(path.is_dir())

    def test_sigkilled_run_leaves_directories_the_next_sweep_removes(self):
        child = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys, time\n"
                "from tauceti_tools import owned_scratch\n"
                "for prefix in ('tauceti-scripts-', 'local-checks-', 'local-dot-notation-'):\n"
                "    path = owned_scratch.mkdtemp(prefix)\n"
                "    (path / 'TauCeti').mkdir()\n"
                "    (path / 'TauCeti/A.lean').write_text('module\\n')\n"
                "    (path / 'TauCeti').chmod(0o500)\n"
                "print('ready', flush=True)\n"
                "time.sleep(60)\n",
            ],
            env=dict(os.environ, TMPDIR=str(self.root), PYTHONPATH=str(ROOT)),
            stdout=subprocess.PIPE,
            text=True,
        )
        with child:
            self.assertEqual(child.stdout.readline().strip(), "ready")
            child.send_signal(signal.SIGKILL)
            child.wait(timeout=30)
        leaked = sorted(self.root.iterdir())
        self.assertEqual(len(leaked), 3)
        self.assertEqual(owned_scratch.sweep(), [])  # within the grace period
        for path in leaked:
            age(path, owned_scratch.GRACE_SECONDS + 60)
        self.assertEqual(sorted(owned_scratch.sweep()), leaked)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_unowned_foreign_and_reused_pid_directories(self):
        dead = self.dead_pid()
        names = {
            "legacy": "local-checks-lb2zvhoe",  # made before owners were recorded: never touched
            "other": f"other-tool-{owned_scratch._namespace()}.{dead}.1-abc",
            "namespace": f"local-checks-{owned_scratch._namespace() + 1}.{dead}.1-abc",
            "dead": f"local-shims-{owned_scratch._namespace()}.{dead}.1-abc",
        }
        start = owned_scratch._start_time(os.getpid())
        if start:  # Linux: this PID, but a process that started at another time
            names["reused"] = f"local-shims-{owned_scratch._namespace()}.{os.getpid()}.{start + 1}-abc"
        for name in names.values():
            (self.root / name).mkdir()
            age(self.root / name, 86400)
        (self.root / f"local-shims-{owned_scratch._namespace()}.{dead}.1-file").write_text("not a directory")
        removed = {path.name for path in owned_scratch.sweep()}
        expected = {names["dead"]} | ({names["reused"]} if "reused" in names else set())
        self.assertEqual(removed, expected)
        for key in ("legacy", "other", "namespace"):
            self.assertTrue((self.root / names[key]).is_dir())


if __name__ == "__main__":
    unittest.main()
