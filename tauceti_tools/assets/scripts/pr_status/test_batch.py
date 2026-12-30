"""Hermetic interruption/resume and artifact-provenance regressions."""

import contextlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from unittest.mock import Mock
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import batch
import core

REAL_UPDATED = batch.updated_prs
REAL_TOUCHED = batch.touched_by_runs


class WorkflowRunTests(unittest.TestCase):
    def fetch(self, rows, query, *, initial_count=None):
        self.calls = []

        def api(path, *, jq=None, paginate=False):
            params = parse_qs(urlsplit(path).query)
            self.calls.append(params)
            selected = [r for r in rows if all(r[k] == params[k][0]
                        for k in ('status', 'event') if k in params)]
            created = params.get('created', [''])[0]
            if created.startswith('>='):
                selected = [r for r in selected if r['created_at'] >= created[2:]]
            elif created:
                lower, upper = created.split('..')
                selected = [r for r in selected if lower <= r['created_at'] <= upper]
            if jq == '.total_count':
                if len(self.calls) == 1 and initial_count is not None:
                    return str(initial_count)
                return str(len(selected))
            self.assertTrue(paginate)
            # Model the API's silent truncation even when pagination is requested.
            return '\n'.join(json.dumps(r) for r in selected[:1000])

        with patch.object(batch.core, 'gh_api', side_effect=api):
            return batch.workflow_runs('pr-build.yml', query)

    def rows(self, stamp, count, **fields):
        return [dict(head_sha=f'{stamp}-{i}', created_at=stamp, status='queued',
                     event='pull_request_target', **fields) for i in range(count)]

    def test_large_active_backlog_keeps_old_runs_and_filters(self):
        rows = (self.rows('2025-01-01T00:00:00Z', 600)
                + self.rows('2026-10-19T09:00:00Z', 501))
        unrelated = {**rows[0], 'head_sha': 'unrelated', 'event': 'push'}
        actual = self.fetch(rows + [unrelated], 'status=queued&event=pull_request_target')
        self.assertCountEqual(actual, rows)
        self.assertTrue(all(c['status'] == ['queued'] and c['event'] == ['pull_request_target']
                            for c in self.calls))

    def test_completed_window_preserves_lower_bound_and_adjacent_seconds(self):
        rows = self.rows('2026-10-19T09:00:00Z', 600) + self.rows('2026-10-19T09:00:01Z', 501)
        rows = [{**r, 'status': 'completed'} for r in rows]
        older = [{**r, 'status': 'completed'} for r in self.rows('2025-01-01T00:00:00Z', 1100)]
        actual = self.fetch(older + rows, 'status=completed&created=>=2026-10-19T09:00:00Z')
        self.assertCountEqual(actual, rows)

    def test_growth_after_count_still_splits_the_listing(self):
        rows = self.rows('2026-10-19T09:00:00Z', 500) + self.rows('2026-10-19T09:00:01Z', 501)
        self.assertCountEqual(self.fetch(rows, 'status=queued', initial_count=999), rows)

    def test_unsplittable_second_fails_instead_of_accepting_partial_results(self):
        with self.assertRaisesRegex(core.RateLimited, 'one second'):
            self.fetch(self.rows('2026-10-19T09:00:00Z', 1001), 'status=queued')


class ResumeTests(unittest.TestCase):
    def setUp(self):
        stack = self.stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        root = stack.enter_context(tempfile.TemporaryDirectory())
        self.path = Path(root) / 'state.json'
        self.args = ['--since', '2026-10-19T08:00:00Z', '--state-in', str(self.path), '--state-out', str(self.path)]
        stack.enter_context(patch.dict(os.environ, {}, clear=True))
        stack.enter_context(patch.object(batch, 'PARALLEL', 1))
        self.heads = stack.enter_context(patch.object(batch, 'open_heads', return_value={'h': [1, 2, 3]}))
        self.updated = stack.enter_context(patch.object(batch, 'updated_prs', return_value=[1, 2, 3]))
        stack.enter_context(patch.object(batch, 'touched_by_runs', return_value=set()))
        self.labels = stack.enter_context(patch.object(batch.labels, 'reconcile'))
        core._BLOCKED_UNTIL = 0
        self.addCleanup(setattr, core, '_BLOCKED_UNTIL', 0)

    def read(self):
        return json.loads(self.path.read_text())

    def test_shared_batches_retain_missing_evidence_and_never_scan_workflow_history(self):
        from tauceti_tools.github_state import Unavailable
        service = SimpleNamespace(repository=batch.REPO, stats={},
                                  _get=Mock(return_value={'revision': 100}),
                                  query=Mock(return_value={'data': [dict(number=n, headRefOid=str(n)*40)
                                                                   for n in (1, 2, 3)]}),
                                  changes=Mock(return_value=(101, [])))
        inventory = service.query.return_value
        service.query.side_effect = lambda operation, **args: (inventory if operation == 'open_prs' else
            dict(revision=100, data=[dict(ref='refs/heads/main', object={'sha': 'b'*40})]))
        self.labels.side_effect = lambda n: (_ for _ in ()).throw(Unavailable('coverage_issue_comments')) if n == '2' else None
        with patch.dict(os.environ, TAUCETI_PR_STATUS_SHARED_EVIDENCE='true'), \
             patch('shared.State', return_value=service), \
             patch.object(batch, 'touched_by_runs', side_effect=AssertionError('no workflow history')), \
             patch.object(batch, 'open_heads', side_effect=AssertionError('no direct inventory')), \
             patch.object(batch, 'updated_prs', side_effect=AssertionError('no direct PR polling')):
            self.assertEqual(batch.main(self.args), 75)
            saved = self.read()
            self.assertEqual(saved['active']['pending'], [2])
            self.assertEqual(saved['retry'], {})
            self.assertEqual(saved['shared_discovery']['revision'], 100)
            self.labels.side_effect = None
            self.labels.reset_mock()
            self.assertEqual(batch.main(self.args), 0)
        self.assertEqual(self.labels.call_args_list[0].args, ('2',))
        self.assertEqual(sum(c.args == ('open_prs',) for c in service.query.call_args_list), 1)
        service.changes.assert_called_once_with(100)
        self.assertEqual(self.read()['shared_discovery']['revision'], 101)

    def test_shared_discovery_covers_changes_arriving_during_assessment(self):
        service = SimpleNamespace(repository=batch.REPO, stats={}, _get=Mock(return_value={'revision': 100}),
                                  query=Mock(return_value={'data': [dict(number=1, headRefOid='a'*40)]}),
                                  changes=Mock(return_value=(101, [dict(kind='issue_comments', id='42', parent='1')])))
        inventory = service.query.return_value
        service.query.side_effect = lambda operation, **args: (inventory if operation == 'open_prs' else
            dict(revision=100, data=[dict(ref='refs/heads/main', object={'sha': 'b'*40})]))
        with patch.dict(os.environ, TAUCETI_PR_STATUS_SHARED_EVIDENCE='true'), patch('shared.State', return_value=service):
            self.assertEqual(batch.main(self.args), 0)
            self.assertEqual(self.read()['shared_discovery']['revision'], 100)
            self.labels.reset_mock()
            self.assertEqual(batch.main(self.args), 0)
        self.labels.assert_called_once_with('1')
        service.changes.assert_called_once_with(100)


    def test_shared_direct_activity_overtakes_retained_background_work(self):
        service = SimpleNamespace(repository=batch.REPO, stats={}, _get=Mock(return_value={'revision': 100}),
                                  query=Mock(return_value={'data': [dict(number=n, headRefOid=str(n)*40)
                                                                   for n in (1, 2, 3, 4)]}),
                                  changes=Mock(return_value=(101, [dict(kind='refs', id='refs/heads/main')])))
        inventory = service.query.return_value
        service.query.side_effect = lambda operation, **args: (inventory if operation == 'open_prs' else
            dict(revision=100, data=[dict(ref='refs/heads/main', object={'sha': 'b'*40})]))
        with patch.dict(os.environ, TAUCETI_PR_STATUS_SHARED_EVIDENCE='true'), \
             patch('shared.State', return_value=service):
            # The seeding batch runs out of time after one PR, retaining 2, 3 and 4.
            self.labels.side_effect = lambda n: (_ for _ in ()).throw(core.RateLimited('quota')) if n == '2' else None
            self.assertEqual(batch.main(self.args), 75)
            self.assertEqual(self.read()['active']['pending'], [2, 3, 4])
            # PR 4's scoreboard changes (direct); the rotating repair covers the rest (broad).
            service.changes.return_value = (102, [dict(kind='refs', id='refs/heads/main'),
                                                  dict(kind='issue_comments', id='42', parent='4')])
            self.labels.side_effect = None
            self.labels.reset_mock()
            self.assertEqual(batch.main(self.args), 0)
        self.assertEqual([c.args[0] for c in self.labels.call_args_list], ['4', '2', '3', '1'])

    def test_shared_batches_report_waits_and_why_prs_were_queued(self):
        service = SimpleNamespace(repository=batch.REPO, stats={}, _get=Mock(return_value={'revision': 100}),
                                  query=Mock(return_value={'data': [dict(number=n, headRefOid=str(n)*40)
                                                                   for n in (1, 2, 3)]}),
                                  changes=Mock(return_value=(101, [dict(kind='refs', id='refs/heads/main'),
                                                                  dict(kind='issue_comments', id='5', parent='3')])))
        inventory = service.query.return_value
        service.query.side_effect = lambda operation, **args: (inventory if operation == 'open_prs' else
            dict(revision=100, data=[dict(ref='refs/heads/main', object={'sha': 'b'*40})]))

        with patch.dict(os.environ, TAUCETI_PR_STATUS_SHARED_EVIDENCE='true'), \
             patch('shared.State', return_value=service), patch.object(batch, 'log') as log:
            # The seeding batch stops at PR 2, retaining 2 and 3.
            self.labels.side_effect = lambda n: (_ for _ in ()).throw(core.RateLimited('quota')) if n == '2' else False
            self.assertEqual(batch.main(self.args), 75)
            self.assertEqual(self.report(log, 'pr-status-queue: '), {'reseed': dict(queued=3, assessed=1, relabelled=0)})
            self.assertEqual(self.read()['queued_reason'], {'2': 'reseed', '3': 'reseed'})
            latency = self.report(log, 'pr-status-latency: ')
            self.assertEqual((latency['background']['assessed'], latency['background']['unassessed']), (1, 2))
            # Main moves, which queues nothing, and PR 3 is reviewed: 3 becomes fresh, 2 keeps its
            # first reason, and the rotating repair queues 1.
            self.labels.side_effect = lambda n: n == '3'
            self.assertEqual(batch.main(self.args), 0)
            self.assertEqual(self.report(log, 'pr-status-queue: '),
                             {'own': dict(queued=1, assessed=1, relabelled=1),
                              'rotation': dict(queued=2, assessed=1, relabelled=0),
                              'reseed': dict(queued=0, assessed=1, relabelled=0)})
            latency = self.report(log, 'pr-status-latency: ')
            self.assertEqual((latency['fresh']['assessed'], latency['fresh']['unassessed']), (1, 0))
            self.assertEqual(latency['background']['assessed'], 2)
            self.assertIn('p95_seconds', latency['fresh'])
            self.assertEqual(self.read()['queued_reason'], {})

    def report(self, log, prefix):
        line = next(c.args[0] for c in reversed(log.call_args_list) if c.args[0].startswith(prefix))
        return json.loads(line[len(prefix):])

    def test_shared_event_pr_ahead_of_the_journal_is_reported_as_own_activity(self):
        self.labels.return_value = True
        with patch.dict(os.environ, TAUCETI_PR_STATUS_SHARED_EVIDENCE='true'), \
             patch('shared.State', return_value=self.shared_service([])), patch.object(batch, 'log') as log:
            self.assertEqual(batch.main(self.args + ['--pr', '99']), 0)
        self.assertEqual(self.report(log, 'pr-status-queue: '), {'own': dict(queued=1, assessed=1, relabelled=1)})
        self.assertEqual(self.report(log, 'pr-status-latency: ')['fresh']['assessed'], 1)

    def test_shared_own_activity_stays_fresh_through_retry_and_a_full_sweep(self):
        service = self.shared_service([1])
        with patch.dict(os.environ, TAUCETI_PR_STATUS_SHARED_EVIDENCE='true'), \
             patch('shared.State', return_value=service), patch.object(batch, 'log') as log:
            self.assertEqual(batch.main(self.args), 0)
            # PR 1 is reviewed and its assessment fails: it moves to the retry queue.
            service.changes.return_value = (101, [dict(kind='issue_comments', id='5', parent='1')])
            self.labels.side_effect = RuntimeError('boom')
            self.assertEqual(batch.main(self.args), 1)
            saved = self.read()
            self.assertEqual((saved['retry'], saved['queued_reason']), ({'1': 1}, {'1': 'own'}))
            latency = self.report(log, 'pr-status-latency: ')
            self.assertEqual((latency['fresh']['unassessed'], latency['background']['unassessed']), (1, 0))
            # A full sweep has no fresh set; the retried PR's wait still counts as fresh.
            service.changes.return_value = (101, [])
            self.labels.side_effect = None
            self.assertEqual(batch.main(self.args + ['--all-open']), 0)
        latency = self.report(log, 'pr-status-latency: ')
        self.assertEqual((latency['fresh']['assessed'], latency['background']['assessed']), (1, 0))
        self.assertEqual(self.report(log, 'pr-status-queue: ')['own']['assessed'], 1)

    def test_shared_fresh_work_in_a_checkpoint_without_queue_reasons_stays_fresh(self):
        service = self.shared_service([1])
        with patch.dict(os.environ, TAUCETI_PR_STATUS_SHARED_EVIDENCE='true'), \
             patch('shared.State', return_value=service), patch.object(batch, 'log') as log:
            self.assertEqual(batch.main(self.args), 0)
            service.changes.return_value = (101, [dict(kind='issue_comments', id='5', parent='1')])
            self.labels.side_effect = core.RateLimited('quota')
            self.assertEqual(batch.main(self.args), 75)
            # As written before queue reasons were recorded.
            saved = self.read()
            del saved['queued_reason']
            self.path.write_text(json.dumps(saved))
            service.changes.return_value = (101, [])
            self.labels.side_effect = None
            self.assertEqual(batch.main(self.args), 0)
        latency = self.report(log, 'pr-status-latency: ')
        self.assertEqual((latency['fresh']['assessed'], latency['background']['assessed']), (1, 0))

    def test_shared_checkpoint_with_prs_queued_by_a_main_move_is_resumed(self):
        service = self.shared_service((1, 2))
        with patch.dict(os.environ, TAUCETI_PR_STATUS_SHARED_EVIDENCE='true'), \
             patch('shared.State', return_value=service), patch.object(batch, 'log') as log:
            self.assertEqual(batch.main(self.args), 0)
            # As left by a batch from when a main move queued every open PR.
            saved = self.read()
            saved.update(active=dict(started_at='2026-10-19T08:10:00Z', completed={}, pending=[1, 2], fresh=[]),
                         queued_reason={'1': 'main', '2': 'main'})
            self.path.write_text(json.dumps(saved))
            self.assertEqual(batch.load_progress(self.path, None)['queued_reason'], {'1': 'main', '2': 'main'})
            self.labels.reset_mock()
            self.assertEqual(batch.main(self.args), 0)
        self.assertEqual([c.args[0] for c in self.labels.call_args_list], ['1', '2'])
        self.assertEqual(self.report(log, 'pr-status-queue: ')['main'], dict(queued=0, assessed=2, relabelled=0))
        self.assertEqual(self.report(log, 'pr-status-latency: ')['background']['assessed'], 2)
        self.assertEqual(self.read()['queued_reason'], {})

    def test_wait_summary_ranks_waits_and_reports_what_is_left(self):
        self.assertEqual(batch.wait_summary(list(range(1, 101)), [7, 900]),
                         dict(assessed=100, unassessed=2, oldest_unassessed_seconds=900,
                              median_seconds=50, p95_seconds=95, max_seconds=100))
        self.assertEqual(batch.wait_summary([], []), dict(assessed=0, unassessed=0, oldest_unassessed_seconds=0))

    def clocked(self, step):
        """A monotonic clock that each assessment advances by ``step`` seconds."""
        clock = [1000.0]
        def assess(number):
            clock[0] += step
        self.labels.side_effect = assess
        return patch.object(batch.time, 'monotonic', side_effect=lambda: clock[0])

    def test_shared_background_rechecks_stop_at_their_budget_after_fresh_prs(self):
        service = self.shared_service((1, 2, 3, 4))
        with patch.dict(os.environ, TAUCETI_PR_STATUS_SHARED_EVIDENCE='true'), \
             patch('shared.State', return_value=service):
            self.assertEqual(batch.main(self.args), 0)  # Seeds the boundary at 100.
            service.changes.return_value = (101, [dict(kind='refs', id='refs/heads/main'),
                                                  dict(kind='issue_comments', id='42', parent='4')])
            self.labels.reset_mock()
            with self.clocked(60):
                self.assertEqual(batch.main(self.args + ['--background-seconds', '100']), 75)
            # Fresh PR 4 ends at 60s; background work may start until 160s: PR 1 at 60s and 2 at 120s.
            self.assertEqual([c.args[0] for c in self.labels.call_args_list], ['4', '1', '2'])
            saved = self.read()
            self.assertEqual(saved['active']['pending'], [3])
            self.assertEqual(saved['last_outcome']['reason'], 'background recheck budget reached')
            # The next batch resumes the retained background work.
            service.changes.return_value = (102, [])
            self.labels.reset_mock()
            self.labels.side_effect = None
            self.assertEqual(batch.main(self.args), 0)
        # Retained PR 3 goes first; the rotating repair then rechecks every open PR.
        self.assertEqual([c.args[0] for c in self.labels.call_args_list], ['3', '1', '2', '4'])

    def test_shared_fresh_prs_left_by_a_stopped_batch_stay_exempt_from_the_cap(self):
        service = self.shared_service((1, 2, 3, 4, 5))
        with patch.dict(os.environ, TAUCETI_PR_STATUS_SHARED_EVIDENCE='true'), \
             patch('shared.State', return_value=service):
            self.assertEqual(batch.main(self.args), 0)
            service.changes.return_value = (101, [dict(kind='pr', id=str(n)) for n in (2, 3, 4)])
            self.labels.side_effect = core.RateLimited('quota')
            self.assertEqual(batch.main(self.args), 75)
            self.assertEqual(self.read()['active']['fresh'], [2, 3, 4])
            service.changes.return_value = (102, [])
            self.labels.reset_mock()
            with self.clocked(60):
                self.assertEqual(batch.main(self.args + ['--background-seconds', '50']), 75)
        # The retained fresh PRs all run; then the cap admits one background recheck.
        self.assertEqual([c.args[0] for c in self.labels.call_args_list], ['2', '3', '4', '1'])
        saved = self.read()
        self.assertEqual(saved['active']['fresh'], [])
        self.assertEqual(saved['last_outcome']['reason'], 'background recheck budget reached')

    def order(self, service, activity, *, event=(), stop_at=None, unavailable=()):
        """The PRs one shared batch checks after ``activity``, ending at ``stop_at``.

        ``event`` holds the PR of the event that started the run, if any.
        """
        from tauceti_tools.github_state import Unavailable
        def assess(number):
            if int(number) == stop_at:
                raise core.RateLimited('quota')
            if int(number) in unavailable:
                raise Unavailable('coverage_statuses')
        self.labels.reset_mock()
        self.labels.side_effect = assess
        revision = service.changes.return_value[0] + 1
        service.changes.return_value = (revision, [dict(kind='pr', id=str(n)) for n in activity])
        with patch.dict(os.environ, TAUCETI_PR_STATUS_SHARED_EVIDENCE='true'), \
             patch('shared.State', return_value=service):
            batch.main(self.args + [arg for n in event for arg in ('--pr', str(n))])
        return [int(c.args[0]) for c in self.labels.call_args_list]

    def test_shared_longest_waiting_own_activity_goes_first(self):
        service = self.shared_service((1, 2, 3, 4, 5))
        self.order(service, [], stop_at=1)  # Seeds the boundary; every PR waits as background work.
        self.assertEqual(self.order(service, [4, 5], stop_at=4), [4])
        # New activity on 5 does not cost it its place, and 1's wait as background work does not count.
        self.assertEqual(self.order(service, [1, 2, 5], stop_at=4), [4])
        self.assertEqual(self.read()['active']['fresh'], [4, 5, 1, 2])
        # The event's own PR still goes first.
        self.assertEqual(self.order(service, [3], event=[2], stop_at=1), [2, 4, 5, 1])
        # Once checked, a PR starts waiting anew.
        self.assertEqual(self.order(service, [2, 4]), [1, 3, 2, 4, 5])

    def test_shared_unavailable_evidence_moves_behind_the_waiting_prs_but_not_new_ones(self):
        service = self.shared_service((1, 2, 3, 4))
        self.order(service, [])
        self.assertEqual(self.order(service, [2, 3, 4], unavailable=[2], stop_at=4), [2, 3, 4])
        self.assertEqual(self.read()['active']['fresh'], [4, 2])
        self.assertEqual(self.order(service, [1]), [4, 2, 1, 3])

    def test_shared_checkpoint_from_before_the_waiting_order_is_resumed(self):
        service = self.shared_service((1, 2, 3, 4))
        self.order(service, [])
        saved = self.read()
        # Newest activity first, and one PR of background work.
        saved['active'] = dict(started_at='2026-10-19T08:10:00Z', completed={}, pending=[3, 4, 2], fresh=[3, 4])
        self.path.write_text(json.dumps(saved))
        self.assertEqual(self.order(service, [1], stop_at=2), [3, 4, 1, 2])
        # A checkpoint older than the fresh list has only background work.
        saved = self.read()
        saved['active'] = dict(started_at='2026-10-19T08:10:00Z', completed={}, pending=[3, 4, 2])
        self.path.write_text(json.dumps(saved))
        self.assertEqual(self.order(service, [1]), [1, 3, 4, 2])

    def test_shared_background_cap_starts_at_dispatch_without_fresh_prs(self):
        service = self.shared_service((1, 2, 3))
        service.changes.return_value = (101, [dict(kind='refs', id='refs/heads/main')])
        with patch.dict(os.environ, TAUCETI_PR_STATUS_SHARED_EVIDENCE='true'), \
             patch('shared.State', return_value=service):
            self.assertEqual(batch.main(self.args), 0)
            self.labels.reset_mock()
            with self.clocked(60):
                self.assertEqual(batch.main(self.args + ['--background-seconds', '90']), 75)
        self.assertEqual([c.args[0] for c in self.labels.call_args_list], ['1', '2'])
        self.assertEqual(self.read()['active']['pending'], [3])

    def test_shared_full_sweep_ignores_the_background_cap(self):
        service = self.shared_service((1, 2, 3))
        with patch.dict(os.environ, TAUCETI_PR_STATUS_SHARED_EVIDENCE='true'), \
             patch('shared.State', return_value=service), self.clocked(60):
            self.assertEqual(batch.main(self.args + ['--all-open', '--background-seconds', '1']), 0)
        self.assertEqual(sorted(c.args[0] for c in self.labels.call_args_list), ['1', '2', '3'])

    def test_shared_batches_drop_retained_numbers_that_are_not_open_prs(self):
        from tauceti_tools.github_state import Unavailable
        service = self.shared_service((1, 2))
        service.query.return_value.update(revision=100, checked_revision=100)
        # Comments on issue 802 and on closed PR 900 name them as changed parents.
        service.changes.return_value = (101, [dict(kind='issue_comments', id='1', parent='802'),
                                              dict(kind='issue_comments', id='2', parent='900')])
        self.labels.side_effect = lambda n: (_ for _ in ()).throw(Unavailable('coverage_pr')) if int(n) > 2 else None
        with patch.dict(os.environ, TAUCETI_PR_STATUS_SHARED_EVIDENCE='true'), \
             patch('shared.State', return_value=service):
            self.assertEqual(batch.main(self.args), 0)  # Seeds the boundary at 100.
            self.assertEqual(batch.main(self.args), 75)
            saved = self.read()
            self.assertEqual(saved['active']['pending'], [802, 900])
            self.assertEqual(set(saved['first_pending']), {'802', '900'})
            service.changes.return_value = (102, [])
            service.query.return_value.update(revision=102, checked_revision=102)
            self.labels.reset_mock()
            self.assertEqual(batch.main(self.args), 0)
        self.assertEqual(sorted(c.args[0] for c in self.labels.call_args_list), ['1', '2'])
        saved = self.read()
        self.assertIsNone(saved['active'])
        self.assertEqual(saved['first_pending'], {})
        self.assertEqual(set(saved['shared_discovery']['heads']), {'1', '2'})

    def test_shared_prefetch_follows_the_queue_without_issue_numbers(self):
        service = SimpleNamespace(repository=batch.REPO, stats={}, _get=Mock(return_value={'revision': 100}),
                                  query=Mock(return_value={'data': [dict(number=n, headRefOid=str(n)*40)
                                                                   for n in (1, 2, 3)]}),
                                  changes=Mock(return_value=(101, [
                                      dict(kind='refs', id='refs/heads/main'),
                                      dict(kind='issue_comments', id='42', parent='3'),
                                      dict(kind='issue_comments', id='43', parent='9')])))
        inventory = service.query.return_value
        service.query.side_effect = lambda operation, **args: (inventory if operation == 'open_prs' else
            dict(revision=100, data=[dict(ref='refs/heads/main', object={'sha': 'b'*40})]))
        with patch.dict(os.environ, TAUCETI_PR_STATUS_SHARED_EVIDENCE='true'), \
             patch('shared.State', return_value=service):
            self.assertEqual(batch.main(self.args), 0)
            seen = []
            self.labels.side_effect = lambda n: seen.append((n, list(core.transport.upcoming)))
            self.assertEqual(batch.main(self.args), 0)
        # A PR leaves the queue of fetches once assessed, whether or not it needed its commits.
        self.assertEqual(seen, [('3', [3, 1, 2]), ('9', [1, 2]), ('1', [1, 2]), ('2', [2])])

    def test_shared_batches_keep_retained_numbers_with_new_activity(self):
        from tauceti_tools.github_state import Unavailable
        service = self.shared_service((1,))
        service.query.return_value.update(revision=100, checked_revision=100)
        service.changes.return_value = (101, [dict(kind='pr', id='9')])
        self.labels.side_effect = lambda n: (_ for _ in ()).throw(Unavailable('coverage_pr')) if n == '9' else None
        with patch.dict(os.environ, TAUCETI_PR_STATUS_SHARED_EVIDENCE='true'), \
             patch('shared.State', return_value=service):
            self.assertEqual(batch.main(self.args), 0)
            self.assertEqual(batch.main(self.args), 75)
            # PR 9 reopens after the inventory the next batch reads (still at 101).
            service.changes.return_value = (102, [dict(kind='pr', id='9')])
            service.query.return_value.update(revision=101, checked_revision=101)
            self.assertEqual(batch.main(self.args), 75)
        self.assertEqual(self.read()['active']['pending'], [9])

    def shared_service(self, numbers):
        service = SimpleNamespace(repository=batch.REPO, stats={}, transport_hold=0,
                                  _get=Mock(return_value={'revision': 100}),
                                  query=Mock(return_value={'data': [dict(number=n, headRefOid=str(n)*40)
                                                                   for n in numbers]}),
                                  changes=Mock(return_value=(101, [])))
        inventory = service.query.return_value
        service.query.side_effect = lambda operation, **args: (inventory if operation == 'open_prs' else
            dict(revision=100, data=[dict(ref='refs/heads/main', object={'sha': 'b'*40})]))
        return service

    def test_shared_main_ref_coverage_miss_is_retried_before_the_batch_gives_up(self):
        from tauceti_tools.github_state import Unavailable
        shared = SimpleNamespace(main_ref=Mock(side_effect=[Unavailable('coverage_refs'), 'main']))
        with patch.object(batch.time, 'sleep') as sleep:
            self.assertEqual(batch.read_main_ref(shared, batch.time.monotonic() + 600), 'main')
        sleep.assert_called_once_with(batch.MAIN_REF_RETRY_DELAYS[0])

    def test_shared_main_ref_retries_are_bounded_and_leave_other_failures_alone(self):
        from tauceti_tools.github_state import Unavailable
        with patch.object(batch.time, 'sleep') as sleep:
            shared = SimpleNamespace(main_ref=Mock(side_effect=Unavailable('coverage_refs')))
            with self.assertRaises(Unavailable):
                batch.read_main_ref(shared, batch.time.monotonic() + 600)
            self.assertEqual(shared.main_ref.call_count, len(batch.MAIN_REF_RETRY_DELAYS) + 1)
            sleep.reset_mock()
            for reason, deadline in (('transport_hold', 600), ('coverage_refs', 1)):
                shared = SimpleNamespace(main_ref=Mock(side_effect=Unavailable(reason)))
                with self.assertRaises(Unavailable):
                    batch.read_main_ref(shared, batch.time.monotonic() + deadline)
                shared.main_ref.assert_called_once_with()
            sleep.assert_not_called()

    def test_shared_transport_hold_pauses_the_batch_instead_of_deferring_every_pr(self):
        from tauceti_tools.github_state import Unavailable
        service, failed = self.shared_service((1, 2, 3)), []
        def assess(number):
            if number == '1' and not failed:
                failed.append(number)
                service.transport_hold = batch.time.monotonic() + 30
                raise Unavailable('transport_HTTPError')
            if service.transport_hold > batch.time.monotonic():
                raise Unavailable('transport_hold')
        self.labels.side_effect = assess
        sleeps = []
        def sleep(seconds):
            sleeps.append(seconds)
            service.transport_hold = 0
        with patch.dict(os.environ, TAUCETI_PR_STATUS_SHARED_EVIDENCE='true'), \
             patch('shared.State', return_value=service), patch.object(batch.time, 'sleep', side_effect=sleep):
            self.assertEqual(batch.main(self.args), 0)
        self.assertEqual(len(sleeps), 1)
        self.assertGreater(sleeps[0], 25)
        self.assertEqual([c.args[0] for c in self.labels.call_args_list], ['1', '1', '2', '3'])
        self.assertIsNone(self.read()['active'])

    def test_shared_transport_hold_past_the_budget_stops_with_work_retained(self):
        from tauceti_tools.github_state import Unavailable
        service = self.shared_service((1, 2, 3))
        def assess(number):
            service.transport_hold = batch.time.monotonic() + 3600
            raise Unavailable('transport_HTTPError')
        self.labels.side_effect = assess
        with patch.dict(os.environ, TAUCETI_PR_STATUS_SHARED_EVIDENCE='true'), \
             patch('shared.State', return_value=service), \
             patch.object(batch.time, 'sleep', side_effect=AssertionError('must not sleep past the budget')):
            self.assertEqual(batch.main(self.args + ['--budget-seconds', '600']), 75)
        self.labels.assert_called_once_with('1')
        self.assertEqual(self.read()['active']['pending'], [1, 2, 3])

    def test_four_inflight_refusals_stop_dispatch_and_restore_bucket_until_reset(self):
        barrier = threading.Barrier(4)
        self.updated.return_value = list(range(1, 101))
        def refusal(*args, **kwargs):
            barrier.wait(timeout=5)
            return subprocess.CompletedProcess([], 1, '',
                'gh: API rate limit already exceeded for installation ID 143500674.')
        def assess(number):
            batch.core.transport.client().graphql('query { rateLimit { cost } }', {})
        self.labels.side_effect = assess
        with patch.object(batch, 'PARALLEL', 4), patch('github_api.subprocess.run', side_effect=refusal) as run, \
             patch('github_api.time.time', return_value=1000):
            self.assertEqual(batch.main(self.args), 75)
        self.assertEqual(run.call_count, 4)
        saved = self.read()
        self.assertEqual(saved['active']['pending'], list(range(1, 101)))
        self.assertEqual(saved['retry'], {})
        self.assertEqual(saved['quota_holds'], [{'credential': 'gh-default', 'resource': 'graphql', 'until': 4605}])
        self.labels.reset_mock()
        self.heads.reset_mock()
        with patch('github_api.time.time', return_value=2000):
            self.assertEqual(batch.main(self.args), 75)
        self.labels.assert_not_called()
        self.heads.assert_not_called()
        self.labels.side_effect = None
        with patch('github_api.time.time', return_value=4606):
            self.assertEqual(batch.main(self.args), 0)
        self.assertEqual(self.labels.call_count, 100)
        self.assertIsNone(self.read()['active'])

    def test_full_sweep_resumes_without_restarting_prefix_or_listing_runs(self):
        with patch.object(batch, 'touched_by_runs', side_effect=AssertionError('sweep must not scan workflow history')):
            self.labels.side_effect = lambda n: (_ for _ in ()).throw(core.RateLimited('quota')) if n == '2' else None
            self.assertEqual(batch.main(self.args + ['--all-open']), 75)
            self.assertEqual(self.read()['active']['pending'], [2, 3])
            self.labels.reset_mock()
            self.labels.side_effect = None
            self.assertEqual(batch.main(self.args + ['--all-open']), 0)
            self.assertEqual([c.args[0] for c in self.labels.call_args_list], ['2', '3'])

    def test_run_discovery_queries_only_installed_workflows(self):
        with patch.object(batch, 'lines', return_value=['.github/workflows/pr-build.yml']), \
                patch.object(batch, 'workflow_runs', return_value=[]) as runs:
            self.assertEqual(REAL_TOUCHED('2026-10-19T08:00:00Z', {}), set())
        self.assertTrue(runs.called)
        self.assertEqual({call.args[0] for call in runs.call_args_list}, {'pr-build.yml'})

    def test_dispatched_builds_recheck_prs_without_trusting_the_workflow_head(self):
        head = "a" * 40
        def discover(row, *, completed=None):
            row = {**dict(head_sha="b" * 40, head_branch="main", event="workflow_dispatch",
                          display_title="pr-build 7", updated_at="2026-10-19T09:00:00Z"), **row}
            with patch.object(batch, 'lines', return_value=['.github/workflows/pr-build.yml']), \
                    patch.object(batch, 'workflow_runs', side_effect=lambda w, q:
                                 [row] if q.startswith('status=completed') else []):
                return REAL_TOUCHED('2026-10-19T08:00:00Z', {head: [7]}, completed)
        self.assertEqual(discover({}), {7})
        self.assertEqual(discover({}, completed={'7': '2026-10-19T09:01:00Z'}), set())
        self.assertEqual(discover({'display_title': 'pr-build 8'}), set())
        self.assertEqual(discover({'event': 'push'}), set())
        self.assertEqual(discover({'event': 'repository_dispatch',
                                  'display_title': f'pr-build pr=7 head={head}'}), {7})
        self.assertEqual(discover({'event': 'repository_dispatch',
                                  'display_title': 'pr-build pr=7 head=' + 'c' * 40}), set())

    def test_labels_need_no_zulip_credentials_or_network(self):
        with patch.dict(os.environ, {}, clear=True), \
                patch('urllib.request.urlopen', side_effect=AssertionError('unexpected network')):
            self.assertEqual(batch.main(self.args), 0)
        self.assertEqual([c.args[0] for c in self.labels.call_args_list], ['1', '2', '3'])
        self.assertIsNone(self.read()['active'])

    def test_quota_failure_resumes_without_repeating_successful_prefix(self):
        def label(number):
            if number == '2':
                core._block_for(600)
                raise core.RateLimited('quota')
        self.labels.side_effect = label
        self.assertEqual(batch.main(self.args), 75)
        failed = self.read()
        self.assertEqual(failed['active']['pending'], [2, 3])
        self.assertEqual(failed['retry'], {})
        self.labels.reset_mock()
        self.heads.reset_mock()
        self.assertEqual(batch.main(self.args), 75)
        self.labels.assert_not_called()
        self.heads.assert_not_called()
        # Simulate the deadline passing, including in the old worker's breaker.
        failed['blocked_until'] = 0
        self.path.write_text(json.dumps(failed))
        core._BLOCKED_UNTIL = 0
        self.labels.side_effect = None
        self.updated.return_value = []
        self.assertEqual(batch.main(self.args), 0)
        self.assertEqual([c.args[0] for c in self.labels.call_args_list], ['2', '3'])
        done = self.read()
        self.assertIsNone(done['active'])
        self.assertGreaterEqual(done['watermark'], failed['active']['started_at'])

    def test_a_mid_scan_change_is_covered_by_the_next_window(self):
        state = batch.load_progress(None, '2026-10-19T08:00:00Z')
        state['active'] = {'started_at': '2026-10-19T09:00:00Z', 'pending': [2], 'completed': {}}
        self.path.write_text(json.dumps(state))
        self.updated.return_value = [3]
        self.assertEqual(batch.main(self.args), 0)
        # PR 3 was the last event and has no future trigger: catch it now.
        self.assertEqual([c.args[0] for c in self.labels.call_args_list], ['2', '3'])
        self.assertEqual(self.updated.call_args.args[0], '2026-10-19T08:58:00Z')
        watermark = self.read()['watermark']
        self.updated.return_value = []
        self.assertEqual(batch.main(self.args), 0)
        expected = batch.iso(batch.dt.datetime.fromisoformat(watermark.replace('Z', '+00:00')) - batch.dt.timedelta(minutes=2))
        self.updated.assert_called_with(expected)

    def test_per_pr_failure_is_queued_without_holding_healthy_work_back(self):
        self.labels.side_effect = lambda n: (_ for _ in ()).throw(RuntimeError('bad input')) if n == '2' else None
        self.assertEqual(batch.main(self.args), 1)
        self.assertEqual(self.read()['retry'], {'2': 1})
        self.updated.return_value = []
        self.labels.reset_mock()
        self.labels.side_effect = None
        self.assertEqual(batch.main(self.args), 0)
        self.labels.assert_called_once_with('2')
        self.assertEqual(self.read()['retry'], {})

    def test_persistent_failure_remains_retryable_after_many_passes(self):
        self.labels.side_effect = lambda n: (_ for _ in ()).throw(RuntimeError('temporary API failure')) if n == '2' else None
        self.assertEqual(batch.main(self.args), 1)
        self.updated.return_value = []
        for _ in range(8):
            self.assertEqual(batch.main(self.args), 1)
        self.assertEqual(self.read()['retry'], {'2': 9})
        self.labels.side_effect = None
        self.assertEqual(batch.main(self.args), 0)
        self.assertEqual(self.read()['retry'], {})

    def test_parallel_completions_leave_no_pending_or_partially_written_state(self):
        with patch.object(batch, 'PARALLEL', 4):
            self.assertEqual(batch.main(self.args), 0)
        self.assertIsNone(self.read()['active'])
        self.assertEqual(self.labels.call_count, 3)

    def test_dry_run_does_not_write_or_reconcile(self):
        self.assertEqual(batch.main(self.args + ['--dry-run']), 0)
        self.assertFalse(self.path.exists())
        self.labels.assert_not_called()

    def test_bad_cooldown_and_duplicate_pending_records_fail_closed(self):
        for value in (True, '600', -1, float('nan'), float('inf')):
            state = batch.load_progress(None, '2026-10-19T08:00:00Z')
            state['blocked_until'] = value
            self.path.write_text(json.dumps(state))
            with self.assertRaises(ValueError):
                batch.load_progress(self.path, 'ignored')
        state['blocked_until'] = 0
        state['active'] = {'started_at': state['watermark'], 'pending': [1, 1], 'completed': {}}
        self.path.write_text(json.dumps(state))
        with self.assertRaises(ValueError):
            batch.load_progress(self.path, 'ignored')

    def test_old_retry_only_artifact_is_migrated(self):
        self.path.write_text('{"2": 3}')
        state = batch.load_progress(self.path, '2026-10-19T08:00:00Z')
        self.assertEqual(state['retry'], {'2': 3})
        self.assertIsNone(state['active'])

    def test_invalid_checkpoint_is_replaced_instead_of_poisoning_future_runs(self):
        for content in ('not JSON', '{"version":1}', '{"version":1,"watermark":null}'):
            self.path.write_text(content)
            self.assertEqual(batch.main(self.args), 0)
            repaired = batch.load_progress(self.path, 'ignored')
            self.assertEqual(repaired['version'], 1)
            self.assertIsNone(repaired['active'])
        self.updated.assert_called_with('2026-10-19T07:58:00Z')


    def test_discovery_ignores_activity_older_than_saved_completion(self):
        rows = ['1 2026-10-19T09:00:00Z',
                '2 2026-10-19T09:02:00Z']
        with patch.object(batch, 'lines', return_value=rows):
            prs = REAL_UPDATED('2026-10-19T08:00:00Z', {'1': '2026-10-19T09:01:00Z'})
        self.assertEqual(prs, [2])

    def test_changes_during_a_completed_check_are_not_skipped_on_resume(self):
        real_datetime = batch.dt.datetime
        class Clock(real_datetime):
            tick = real_datetime(2026, 10, 19, 9, tzinfo=batch.dt.timezone.utc)
            @classmethod
            def now(cls, tz=None):
                return cls.tick
        def label(number):
            if number == '1':
                Clock.tick = real_datetime(2026, 10, 19, 9, 1, tzinfo=batch.dt.timezone.utc)
            elif number == '2':
                core._block_for(60)
                raise core.RateLimited('quota')
        self.labels.side_effect = label
        with patch.object(batch.dt, 'datetime', Clock):
            self.assertEqual(batch.main(self.args), 75)
        # A build finishing at 09:00:30 may have arrived after the snapshot read.
        # Its update must not be suppressed by the later 09:01 completion time.
        self.assertEqual(self.read()['active']['completed']['1'], '2026-10-19T09:00:00Z')


class ProvenanceTests(unittest.TestCase):
    def test_exact_restore_selector_rejects_untrusted_pr_workflows(self):
        query = Path(__file__).with_name('trusted-run.jq').read_text()
        base = {'repository': {'full_name': 'TauCetiProject/TauCeti'},
                'head_repository': {'full_name': 'TauCetiProject/TauCeti'},
                'event': 'workflow_run', 'path': '.github/workflows/pr-status.yml', 'head_branch': 'main'}
        cases = [(base, True), ({**base, 'event': 'pull_request'}, False),
            ({**base, 'event': 'pull_request_target', 'head_branch': 'fork-branch',
              'head_repository': {'full_name': 'someone/fork'}}, True),
            ({**base, 'head_repository': {'full_name': 'someone/fork'}}, False),
            ({**base, 'path': '.github/workflows/untrusted.yml'}, False),
            ({**base, 'repository': {'full_name': 'someone/fork'}}, False)]
        for run, expected in cases:
            actual = subprocess.run(['jq', '-r', query], input=json.dumps(run), text=True,
                                    capture_output=True, check=True)
            self.assertEqual(actual.stdout.strip(), str(expected).lower())


if __name__ == '__main__':
    unittest.main()
