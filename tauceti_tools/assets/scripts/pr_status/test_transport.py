"""One fetch brings in the commits of many pull requests, and never decides a merge base."""

import contextlib
import io
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import core  # noqa: F401  (puts the shared scripts on the import path)
import transport

from tauceti_tools import git_inputs

REAL_GIT = git_inputs._git


class PrefetchTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.source = root / 'source'
        self.source.mkdir()
        self.git('init', '-q', '-b', 'main')
        for key, value in (('user.name', 'fixture'), ('user.email', 'fixture@example.org'),
                           ('uploadpack.allowFilter', 'true'), ('uploadpack.allowAnySHA1InWant', 'true')):
            self.git('config', key, value)
        self.git('commit', '-q', '--allow-empty', '-m', 'base')
        self.base = self.git('rev-parse', 'HEAD')
        self.git('commit', '-q', '--allow-empty', '-m', 'main')
        self.main = self.git('rev-parse', 'HEAD')
        # Nothing but refs/pull/N/head names these commits, as for a pull request from a fork.
        self.heads = {n: self.push(n, 'first') for n in range(1, 7)}
        self.api = transport.ReconciliationAPI()
        self.api.git_cache = str(root / 'cache')
        self.api.upcoming = list(self.heads)
        self.fetches = []
        self.caps = []
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(git_inputs, '_git', side_effect=self.local_git))
        stack.enter_context(patch.object(transport, 'PREFETCH', 2))
        self.log = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.source), *args], text=True,
                                       stderr=subprocess.DEVNULL).strip()

    def push(self, number, message):
        head = self.git('commit-tree', self.base + '^{tree}', '-p', self.base, '-m', f'{message} {number}')
        self.git('update-ref', f'refs/pull/{number}/head', head)
        return head

    def local_git(self, directory, args, *a, **kw):
        """The real git, with GitHub replaced by the fixture."""
        if args[0] == 'fetch':
            self.fetches.append([arg[1:].partition(':')[0] for arg in args if arg.startswith('+')])
            self.caps.append(kw['disk_cap'])
        return REAL_GIT(directory, [str(self.source) if arg == 'https://github.com/o/r' else arg for arg in args],
                        *a, **kw)

    def merge_base(self, number):
        return self.api.merge_base('o/r', number, self.main, self.heads[number])

    @staticmethod
    def chunk(*numbers):
        return ['refs/heads/main', *(f'refs/pull/{n}/head' for n in numbers)]

    def test_prs_share_fetches_that_reach_a_bounded_distance_ahead(self):
        self.assertEqual(self.merge_base(1), self.base)
        self.assertEqual(self.fetches, [self.chunk(1, 2, 3)])
        self.assertEqual([self.merge_base(n) for n in (2, 3)], [self.base] * 2)
        self.assertEqual(len(self.fetches), 1)
        # 4 is still being read when 5 needs its commits, and does not start a fetch of its own.
        self.assertEqual([self.merge_base(n) for n in (5, 4)], [self.base] * 2)
        self.assertEqual(self.fetches, [self.chunk(1, 2, 3), self.chunk(4, 5, 6)])
        self.assertEqual(self.api.git_stats['fetches'], 2)

    def test_prs_already_assessed_do_not_enlarge_a_fetch(self):
        # Queued first, 1 to 3 needed no commits (recorded comparisons, drafts, held PRs).
        for number in (1, 2, 3):
            self.api.comparisons[str(number)] = dict(repository='o/r', base=self.main, head=self.heads[number],
                                                    merge_base=self.base)
            self.assertEqual(self.merge_base(number), self.base)
            self.api.finished(number)
        self.assertEqual(self.merge_base(4), self.base)
        self.assertEqual(self.fetches, [self.chunk(4, 5, 6)])

    def test_parallel_workers_wait_for_the_fetch_that_covers_them(self):
        with patch.object(transport, 'PREFETCH', 100), ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(set(pool.map(self.merge_base, self.heads)), {self.base})
        self.assertEqual(self.fetches, [self.chunk(*self.heads)])

    def test_a_recorded_comparison_fetches_nothing(self):
        self.api.comparisons['1'] = dict(repository='o/r', base=self.main, head=self.heads[1], merge_base=self.base)
        self.assertEqual(self.merge_base(1), self.base)
        self.assertEqual(self.fetches, [])

    def test_a_pr_outside_the_queue_is_fetched_alone(self):
        self.api.upcoming = [2]
        self.assertEqual(self.merge_base(1), self.base)
        self.assertEqual(self.fetches, [[self.main, self.heads[1]]])

    def test_a_head_replaced_after_it_was_read_costs_only_its_own_fetch(self):
        self.push(1, 'second')
        self.assertEqual([self.merge_base(n) for n in (1, 2, 3)], [self.base] * 3)
        self.assertEqual(self.fetches, [self.chunk(1, 2, 3), [self.main, self.heads[1]]])
        # Whichever comes first into an empty cache downloads main's whole history.
        self.assertEqual(self.caps, [git_inputs.MAX_ANCESTRY_BYTES] * 2)
        self.assertEqual(self.api.comparisons['1'], dict(repository='o/r', base=self.main, head=self.heads[1],
                                                         merge_base=self.base))

    def test_a_head_that_is_gone_fails_only_its_own_pr(self):
        self.heads[1] = 'f' * 40
        with self.assertRaises(RuntimeError):
            self.merge_base(1)
        self.assertEqual([self.merge_base(n) for n in (2, 3)], [self.base] * 2)
        self.assertEqual(self.fetches, [self.chunk(1, 2, 3), [self.main, 'f' * 40]])

    def test_a_failed_shared_fetch_falls_back_to_single_ones_and_is_not_repeated(self):
        self.git('update-ref', '-d', 'refs/pull/3/head')
        self.assertEqual([self.merge_base(n) for n in (1, 2)], [self.base] * 2)
        self.assertEqual(self.fetches, [self.chunk(1, 2, 3)] + [[self.main, self.heads[n]] for n in (1, 2)])
        self.assertIn('could not fetch 3 PRs together', self.log.getvalue())
        self.assertEqual(self.merge_base(4), self.base)
        self.assertEqual(self.fetches[-1], self.chunk(4, 5, 6))

    def test_a_timed_out_or_oversized_shared_fetch_falls_back(self):
        shared = git_inputs.prefetch_ancestry
        for number, name, value, message in ((1, 'PREFETCH_TIMEOUT', 0, 'timed out'),
                                             (4, 'MAX_ANCESTRY_BYTES', -1 << 40, 'objects downloaded exceed')):
            def limited(*args, **kw):
                # Not around the single fetch that follows, which has the same cap.
                with patch.object(git_inputs, name, value):
                    return shared(*args, **kw)
            # This small shared fetch can finish before it is stopped, but does not bring in a replaced head.
            self.push(number, 'second')
            with self.subTest(name), patch.object(git_inputs, 'prefetch_ancestry', limited):
                self.assertEqual(self.merge_base(number), self.base)
                self.assertRegex(self.log.getvalue(), message)
                self.assertEqual(self.fetches[-1], [self.main, self.heads[number]])
                self.assertEqual(self.caps[-1], git_inputs.MAX_ANCESTRY_BYTES)


if __name__ == '__main__':
    unittest.main()
