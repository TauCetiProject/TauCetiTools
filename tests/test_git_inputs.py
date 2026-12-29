"""Exact Git snapshots reuse objects and handle filenames through machine output."""

import contextlib
import fcntl
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from tauceti_tools.git_inputs import _du, _git, _git_env, changed_paths, snapshot, merge_base, prefetch_ancestry


@contextlib.contextmanager
def without_waitid():
    """CPython has no os.waitid on macOS before 3.13."""
    saved = os.__dict__.pop("waitid", None)
    try:
        yield
    finally:
        if saved is not None:
            os.waitid = saved


class GitInputs(unittest.TestCase):
    def test_merge_bases_use_complete_cached_ancestry_without_warm_fetches(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, cache = root/'source', root/'cache'
            source.mkdir()
            def git(*args):
                return subprocess.check_output(['git', '-C', str(source), *args],
                                               stderr=subprocess.DEVNULL, text=True).strip()
            git('init', '-q', '-b', 'main')
            git('config', 'user.name', 'fixture')
            git('config', 'user.email', 'fixture@example.org')
            git('config', 'uploadpack.allowFilter', 'true')
            def commit(name):
                (source/name).write_text(name)
                git('add', '.')
                git('commit', '-qm', name)
                return git('rev-parse', 'HEAD')
            base = commit('base')
            main = commit('main')
            git('checkout', '-qb', 'feature', base)
            first = commit('first')
            head = commit('head')
            caps = []
            def cold(repo, args, *a, **kw):
                if args[0] == 'fetch':
                    caps.append(kw['disk_cap'])
                return _git(repo, args, *a, **kw)
            with patch('tauceti_tools.git_inputs.MAX_ANCESTRY_BYTES', 123 << 20):
                self.assertEqual(merge_base(source, main, head, cache_dir=cache, run_git=cold), base)
            self.assertEqual(caps, [123 << 20])
            def warm(repo, args, *a, **kw):
                self.assertNotEqual(args[0], 'fetch', 'verified cached ancestry must need no network')
                return _git(repo, args, *a, **kw)
            with patch('tauceti_tools.git_inputs._git', side_effect=warm):
                self.assertEqual(merge_base(source, main, head, cache_dir=cache), base)
                self.assertEqual(merge_base(source, first, head, cache_dir=cache), first)
            git('checkout', '-q', 'main')
            moved = commit('moved')
            self.assertEqual(merge_base(source, moved, head, cache_dir=cache), base)

    def test_shared_ancestry_cache_outgrows_the_fetch_cap_without_repacking(self):
        # One pr-status run fetches hundreds of pull requests into one cache. Automatic gc would
        # write a second copy of it inside a fetch, and the cap bounds a download, not the cache.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, cache, cap = root/'source', root/'cache', 1 << 18
            source.mkdir()
            def git(*args, cwd=source, stdin=None):
                return subprocess.check_output(['git', '-C', str(cwd), *args], input=stdin,
                                               stderr=subprocess.DEVNULL, text=True).strip()
            def head(size):
                # An ancestry fetch carries commits only, so the message sets the size of the download.
                return git('commit-tree', base + '^{tree}', '-p', base, stdin=os.urandom(size).hex())
            def fetch(sha):
                with snapshot(source, base, sha, cache_dir=cache, ancestry=True, fetch_limit=cap):
                    return {p.name for p in (cache/'objects/pack').glob('*.pack')}
            git('init', '-q', '-b', 'main')
            git('config', 'user.name', 'fixture')
            git('config', 'user.email', 'fixture@example.org')
            git('config', 'uploadpack.allowFilter', 'true')
            git('config', 'uploadpack.allowAnySHA1InWant', 'true')
            git('commit', '-q', '--allow-empty', '-m', 'base')
            base = git('rev-parse', 'HEAD')
            before = fetch(head(cap // 4))
            git('config', 'gc.autoPackLimit', '2', cwd=cache)
            for _ in range(6):
                after = fetch(head(cap // 4))
                self.assertLess(before, after, 'an ancestry fetch repacked the cache')
                before = after
            self.assertGreater(_du(cache), cap)
            with self.assertRaisesRegex(RuntimeError, 'objects downloaded exceed'):
                fetch(head(cap * 2))
            # What a killed fetch leaves does not count next time, so it must not pile up either.
            (cache/'objects/pack/tmp_pack_partial').write_bytes(b'partial')
            fetch(head(cap // 4))
            self.assertEqual(list((cache/'objects/pack').glob('tmp_pack_*')), [])

    def test_cached_merge_bases_need_no_lock_and_never_trust_partial_history(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, cache = root/'source', root/'cache'
            source.mkdir()
            def git(*args, cwd=source):
                return subprocess.check_output(['git', '-C', str(cwd), *args],
                                               stderr=subprocess.DEVNULL, text=True).strip()
            def commit(name):
                git('commit', '-q', '--allow-empty', '-m', name)
                return git('rev-parse', 'HEAD')
            git('init', '-q', '-b', 'main')
            git('config', 'user.name', 'fixture')
            git('config', 'user.email', 'fixture@example.org')
            # No uploadpack.allowFilter: git must keep the pack of a filtered fetch even then.
            git('config', 'uploadpack.allowAnySHA1InWant', 'true')
            base = commit('base')
            main = commit('main')
            git('checkout', '-qb', 'feature', base)
            head = commit('head')
            prefetch_ancestry(source, ['refs/heads/main', 'refs/heads/feature'], cache_dir=cache)
            self.assertEqual(git('count-objects', cwd=cache).split()[0], '0', 'a fetch was unpacked object by object')
            # Another thread is fetching: it holds the lock and has written part of a pack.
            partial = cache/'objects/pack/tmp_pack_live'
            partial.write_bytes(b'partial')
            with open(f'{cache}.lock', 'a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                self.assertEqual(merge_base(source, main, head, cache_dir=cache), base)
            self.assertTrue(partial.exists(), "a reader removed a live fetch's pack")
            # Cut off below `fork`, the history offers only `base`, reached through the merge's other parent.
            fork = commit('fork')
            tip = commit('tip')
            merged = git('commit-tree', fork + '^{tree}', '-p', git('commit-tree', fork + '^{tree}', '-p', fork, '-m', 'x'),
                         '-p', base, '-m', 'merge')
            git('branch', 'merged', merged)
            prefetch_ancestry(source, ['refs/heads/feature', 'refs/heads/merged'], cache_dir=cache)
            def cut(repo, args, *a, **kw):
                if args[0] == 'merge-base':
                    (cache/'shallow').write_text(git('rev-parse', 'merged^1') + '\n')
                return _git(repo, args, *a, **kw)
            self.assertEqual(merge_base(source, tip, merged, cache_dir=cache, run_git=cut), fork)
            # The next caller sees the shallow cache and completes it.
            self.assertEqual(merge_base(source, tip, merged, cache_dir=cache), fork)
            self.assertFalse((cache/'shallow').exists())

    def test_a_shallow_cache_may_be_completed_while_another_thread_checks_it(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, cache = root/'source', root/'cache'
            source.mkdir()
            def git(*args):
                return subprocess.check_output(['git', '-C', str(source), *args],
                                               stderr=subprocess.DEVNULL, text=True).strip()
            git('init', '-q')
            git('config', 'user.name', 'fixture')
            git('config', 'user.email', 'fixture@example.org')
            git('config', 'uploadpack.allowFilter', 'true')
            git('commit', '-q', '--allow-empty', '-m', 'base')
            base = git('rev-parse', 'HEAD')
            git('commit', '-q', '--allow-empty', '-m', 'head')
            head = git('rev-parse', 'HEAD')
            with snapshot(source, base, head, cache_dir=cache):
                self.assertGreater((cache/'shallow').stat().st_size, 0)
            fetches, completed, real_stat = [], [], os.stat
            def record(repo, args, *a, **kw):
                if args[0] == 'fetch':
                    fetches.append(args)
                return _git(repo, args, *a, **kw)
            def find():
                return merge_base(source, base, head, cache_dir=cache, run_git=record)
            def stat(path, *a, **kw):
                result = real_stat(path, *a, **kw)
                if path == str(cache/'shallow') and threading.current_thread() is reader and not completed:
                    # The reader has seen the file. Another thread now completes the history.
                    completed.append(pool.submit(find).result())
                    self.assertFalse((cache/'shallow').exists())
                return result
            reader = threading.current_thread()
            with ThreadPoolExecutor(1) as pool, patch('os.stat', stat):
                self.assertEqual(find(), base)
            self.assertEqual(completed, [base])
            self.assertEqual(['--unshallow' in args for args in fetches], [True])

    def test_an_empty_cache_inside_another_repository_is_not_answered_by_it(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def git(*args):
                return subprocess.check_output(['git', '-C', str(root), *args],
                                               stderr=subprocess.DEVNULL, text=True).strip()
            git('init', '-q')
            git('config', 'user.name', 'fixture')
            git('config', 'user.email', 'fixture@example.org')
            git('commit', '-q', '--allow-empty', '-m', 'base')
            base, calls = git('rev-parse', 'HEAD'), []
            def record(repo, args, *a, **kw):
                calls.append(args[0])
                return _git(repo, args, *a, **kw)
            (root/'cache').mkdir()
            self.assertEqual(merge_base(root, base, base, cache_dir=root/'cache', run_git=record), base)
            self.assertIn('fetch', calls)

    def test_merge_base_after_a_fetch_runs_without_the_cache_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, cache = root/'source', root/'cache'
            source.mkdir()
            def git(*args):
                return subprocess.check_output(['git', '-C', str(source), *args],
                                               stderr=subprocess.DEVNULL, text=True).strip()
            git('init', '-q')
            git('config', 'user.name', 'fixture')
            git('config', 'user.email', 'fixture@example.org')
            git('config', 'uploadpack.allowFilter', 'true')
            git('commit', '-q', '--allow-empty', '-m', 'base')
            base, calls = git('rev-parse', 'HEAD'), []
            def check_unlocked(repo, args, *a, **kw):
                calls.append(args[0])
                if args[0] == 'merge-base':
                    with open(f'{cache}.lock', 'a') as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # BlockingIOError while still held
                        fcntl.flock(lock, fcntl.LOCK_UN)
                return _git(repo, args, *a, **kw)
            self.assertEqual(merge_base(source, base, base, cache_dir=cache, run_git=check_unlocked), base)
            self.assertIn('fetch', calls)

    def test_snapshots_are_shallow_reusable_and_keep_named_comparison_refs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            cache = root / "cache"

            def git(*args):
                return subprocess.check_output(["git", *map(str, args)], stderr=subprocess.DEVNULL, text=True).strip()

            git("init", "-q", source)
            git("-C", source, "config", "user.name", "fixture")
            git("-C", source, "config", "user.email", "fixture@example.org")
            for i in range(80):
                (source / f"module-{i}.lean").write_text(f"def value{i} := {i}\n")
            git("-C", source, "add", ".")
            git("-C", source, "commit", "-qm", "base")
            base = git("-C", source, "rev-parse", "HEAD")
            target = source / "module-0.lean"
            target.write_text("def value0 := 1\n")
            git("-C", source, "commit", "-qam", "first head")
            first = git("-C", source, "rev-parse", "HEAD")
            with snapshot(str(source), base, first, cache_dir=cache, complete=True) as (repo, env):
                self.assertEqual(_git(repo, ["rev-parse", "refs/tauceti/review/head"], env, 10).decode().strip(), first)
                self.assertEqual(_git(repo, ["rev-list", "--count", "refs/tauceti/review/base"], env, 10).strip(), b"1")

            def objects():
                values = dict(line.split(": ", 1) for line in git("-C", cache, "count-objects", "-v").splitlines())
                return int(values["count"]) + int(values["in-pack"])

            before = objects()
            target.write_text("def value0 := 2\n")
            git("-C", source, "commit", "-qam", "second head")
            second = git("-C", source, "rev-parse", "HEAD")
            with snapshot(str(source), base, second, cache_dir=cache, complete=True) as (repo, env):
                self.assertEqual(
                    _git(repo, ["rev-parse", "refs/tauceti/review/head"], env, 10).decode().strip(), second
                )
            self.assertLess(objects() - before, 10, "second review transferred the unchanged snapshot again")

    def test_lock_left_by_a_killed_fetch_does_not_block_the_next_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, cache = root / "source", root / "cache"

            def commit(name):
                (source / name).write_text(name)
                git("add", ".")
                git("commit", "-qm", name)
                return git("rev-parse", "HEAD")

            def git(*args):
                return subprocess.check_output(
                    ["git", "-C", str(source), *args], stderr=subprocess.DEVNULL, text=True
                ).strip()

            source.mkdir()
            git("init", "-q")
            git("config", "user.name", "fixture")
            git("config", "user.email", "fixture@example.org")
            base, first = commit("base"), commit("first")
            with snapshot(str(source), base, first, cache_dir=cache, complete=True):
                pass
            (cache / "shallow.lock").write_text("partial")
            second = commit("second")
            with snapshot(str(source), base, second, cache_dir=cache, complete=True) as (repo, env):
                self.assertEqual(
                    _git(repo, ["rev-parse", "refs/tauceti/review/head"], env, 10).decode().strip(), second
                )
            self.assertFalse((cache / "shallow.lock").exists())

    def test_cache_lock_outlives_a_killed_owner_until_its_git_exits(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, cache, pidfile = root / "source", root / "cache", root / "git.pid"

            def git(*args):
                return subprocess.check_output(
                    ["git", "-C", str(source), *args], stderr=subprocess.DEVNULL, text=True
                ).strip()

            source.mkdir()
            git("init", "-q")
            git("config", "user.name", "fixture")
            git("config", "user.email", "fixture@example.org")
            (source / "base").write_text("base")
            git("add", ".")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")
            # The owner takes the cache, then runs a git that records its PID and outlives the owner.
            owner = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "import sys\n"
                    "from tauceti_tools.git_inputs import _git, snapshot\n"
                    "with snapshot(sys.argv[1], sys.argv[2], sys.argv[2], cache_dir=sys.argv[3]) as (repo, env):\n"
                    "    _git(repo, ['hold'], env, None, config=(f'alias.hold=!echo $$ > {sys.argv[4]}; exec sleep 60',))\n",
                    str(source),
                    base,
                    str(cache),
                    str(pidfile),
                ],
                cwd=Path(__file__).resolve().parents[1],
            )
            try:
                deadline = time.monotonic() + 60
                while not (pidfile.exists() and pidfile.read_text().strip()):
                    self.assertIsNone(owner.poll(), "the owner exited before its git started")
                    self.assertLess(time.monotonic(), deadline, "the owner's git never started")
                    time.sleep(0.05)
                group = os.getpgid(int(pidfile.read_text()))
                # Stop the git and its guardian so the guardian cannot kill them on the owner's death,
                # then kill the owner: its git still holds the cache.
                os.killpg(group, signal.SIGSTOP)
                owner.kill()
                owner.wait()
                with open(str(cache) + ".lock", "a") as lock:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    # Resumed, the guardian sees the owner's pipe close and kills the git; the cache
                    # is then free.
                    os.killpg(group, signal.SIGCONT)
                    deadline = time.monotonic() + 30
                    while True:
                        try:
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            self.assertLess(time.monotonic(), deadline, "the killed owner's git kept the cache")
                            time.sleep(0.05)
            finally:
                owner.kill()
                owner.wait()
                if pidfile.exists() and pidfile.read_text().strip():
                    try:
                        os.killpg(os.getpgid(int(pidfile.read_text())), signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass

    def test_changed_paths_preserve_quoted_names_and_detect_renames(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def git(*args):
                return subprocess.check_output(
                    ["git", "-C", str(root), *args], stderr=subprocess.DEVNULL, text=True
                ).strip()

            git("init", "-q")
            git("config", "user.name", "fixture")
            git("config", "user.email", "fixture@example.org")
            git("config", "uploadpack.allowFilter", "true")
            old = root / "old.lean"
            old.write_text("example : True := trivial\n")
            git("add", ".")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")
            old.rename(root / "space and\nnewline.lean")
            git("add", "-A")
            git("commit", "-qm", "rename")
            head = git("rev-parse", "HEAD")
            self.assertEqual(changed_paths(str(root), base, head), ["space and\nnewline.lean"])

    def test_git_runs_fails_and_is_killed_without_waitid(self):
        with without_waitid(), tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _git(directory, ["init", "-q", "--bare"], _git_env(), 30)
            self.assertTrue((root / "HEAD").is_file())
            with self.assertRaisesRegex(RuntimeError, "git rev-parse failed"):
                _git(directory, ["rev-parse", "--verify", "missing"], _git_env(), 30)
            # A guardian that closes its own stdout and lives on: EOF arrives at once, so the
            # timer has to interrupt the fallback wait itself.
            stand_in = "import os,time\nos.close(1)\ntime.sleep(60)\n"
            started = time.monotonic()
            with patch("tauceti_tools.git_inputs._GIT_OWNER", stand_in):
                with self.assertRaisesRegex(RuntimeError, "git diff timed out"):
                    _git(directory, ["diff"], _git_env(), 1)
            self.assertLess(time.monotonic() - started, 20)


if __name__ == "__main__":
    unittest.main()
