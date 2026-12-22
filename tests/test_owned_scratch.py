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
        namespace, pid, _start, group = path.name.removeprefix("local-checks-").split("-")[0].split(".")
        self.assertEqual(int(pid), os.getpid())
        self.assertEqual(int(group), os.getpgid(0))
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
            start_new_session=True,  # its own process group, killed whole as an agent timeout does
        )
        with child:
            self.assertEqual(child.stdout.readline().strip(), "ready")
            os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=30)
        leaked = sorted(self.root.iterdir())
        self.assertEqual(len(leaked), 3)
        self.assertEqual(owned_scratch.sweep(), [])  # within the grace period
        for path in leaked:
            age(path, owned_scratch.GRACE_SECONDS + 60)
        self.assertEqual(sorted(owned_scratch.sweep()), leaked)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_unowned_foreign_reused_and_grouped_directories(self):
        dead = self.dead_pid()
        ns = owned_scratch._namespace()
        names = {
            "legacy": "local-checks-lb2zvhoe",  # made before owners were recorded: never touched
            "unknown": "local-checks-0.0.0.0-abc",  # no owner could be recorded
            "other": f"other-tool-{ns}.{dead}.1.{dead}-abc",
            "namespace": f"local-checks-{ns + 1}.{dead}.1.{dead}-abc",
            "group": f"local-checks-{ns}.{dead}.1.{os.getpgid(0)}-abc",  # this live group may still use it
            "dead": f"local-shims-{ns}.{dead}.1.{dead}-abc",
        }
        start = owned_scratch._start_time(os.getpid())
        if start:  # Linux: this PID, but a process that started at another time
            names["reused"] = f"local-shims-{ns}.{os.getpid()}.{start + 1}.{dead}-abc"
        for name in names.values():
            (self.root / name).mkdir()
            age(self.root / name, 3600)
        (self.root / f"local-shims-{ns}.{dead}.1.{dead}-file").write_text("not a directory")
        removed = {path.name for path in owned_scratch.sweep()}
        expected = {names["dead"]} | ({names["reused"]} if "reused" in names else set())
        self.assertEqual(removed, expected)
        for key in ("legacy", "unknown", "other", "namespace", "group"):
            self.assertTrue((self.root / names[key]).is_dir())
        age(self.root / names["group"], owned_scratch.GROUP_SECONDS + 60)  # a long-lived group's leftover
        self.assertEqual([path.name for path in owned_scratch.sweep()], [names["group"]])

    def test_removal_never_touches_the_holding_directory(self):
        holder = self.root / "holder"
        holder.mkdir()
        holder.chmod(0o1777 if os.getuid() == 0 else 0o755)
        before = holder.stat().st_mode
        tree = holder / "local-checks-x"
        (tree / "TauCeti").mkdir(parents=True)
        (tree / "TauCeti/A.lean").write_text("module\n")
        (tree / "TauCeti").chmod(0o500)
        owned_scratch.remove_tree(tree)
        self.assertFalse(tree.exists())
        owned_scratch.remove_tree(tree)  # a concurrent sweep got there first
        self.assertEqual(holder.stat().st_mode, before)

    def test_world_writable_root_without_sticky_bit_is_not_swept(self):
        dead = self.dead_pid()
        path = self.root / f"local-shims-{owned_scratch._namespace()}.{dead}.1.{dead}-abc"
        path.mkdir()
        age(path, 3600)
        self.root.chmod(0o777)
        self.addCleanup(self.root.chmod, 0o700)
        self.assertEqual(owned_scratch.sweep(), [])
        self.root.chmod(0o1777)
        self.assertEqual(owned_scratch.sweep(), [path])


if __name__ == "__main__":
    unittest.main()
