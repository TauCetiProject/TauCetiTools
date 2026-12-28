"""Shared evidence contract tests; unavailable reads never call GitHub directly."""

import http.client
import io
import json
import unittest
import urllib.error
from unittest.mock import patch

from tauceti_tools.github_state import REPAIR_BUDGET, State, Unavailable


def page(data, **extra):
    return dict(version=1, repository='org/repo', operation='issue_comments', status='ok',
                complete=True, coverage='complete', revision=10, data=data, **extra)


class SharedStateTests(unittest.TestCase):
    def query(self, responses):
        state = State('org/repo', token='secret')
        stream = [io.BytesIO(json.dumps(row).encode()) for row in responses]
        with patch('urllib.request.urlopen', side_effect=stream):
            return state.query('issue_comments', number=7)

    def test_complete_pages_retain_snapshot_revision(self):
        result = self.query([page([{'id': '1'}], cursor='next'), page([{'id': '2'}])])
        self.assertEqual(result['data'], [{'id': '1'}, {'id': '2'}])
        self.assertEqual(result['revision'], 10)

    def test_incomplete_mixed_or_wrong_identity_never_becomes_empty_history(self):
        for key, value in [('complete', False), ('coverage', 'webhook_observed'),
                           ('repository', 'org/other'), ('operation', 'reviews'), ('status', 'unavailable')]:
            bad = page([])
            bad[key] = value
            with self.subTest(key=key), self.assertRaises(Unavailable):
                self.query([bad])
        bad = page([])
        bad['revision'] = 11
        with self.assertRaisesRegex(Unavailable, 'mixed_pagination_revision'):
            self.query([page([], cursor='next'), bad])

    def test_change_boundary_is_read_completely_and_keeps_later_events_pending(self):
        state = State('org/repo')
        pages = [dict(revision=20, reset=False, changes=[{'revision': 11}, {'revision': 12}]),
                 dict(revision=21, reset=False, changes=[{'revision': 20}, {'revision': 21}])]
        with patch.object(state, '_get', side_effect=pages) as read:
            boundary, changed = state.changes(10)
        self.assertEqual(boundary, 20)
        self.assertEqual([row['revision'] for row in changed], [11, 12, 20])
        self.assertEqual(read.call_args.kwargs, {'after': '12'})

    def test_gap_requires_backfill(self):
        state = State('org/repo')
        with patch.object(state, '_get', return_value=dict(revision=20, reset=True, changes=[])):
            with self.assertRaisesRegex(Unavailable, 'change_log_gap'):
                state.changes(1)

    def test_total_pagination_size_is_bounded(self):
        state = State('org/repo')
        with patch('tauceti_tools.github_state.MAX_BYTES', 32), \
             patch.object(state, '_get', side_effect=[page(['x'*30], cursor='next'), page(['y'*30])]):
            with self.assertRaisesRegex(Unavailable, 'snapshot_too_large'):
                state.query('issue_comments', number=7)

    def test_revalidation_header_bounds_coherence_without_mutating_wire_revision(self):
        reply = io.BytesIO(json.dumps(page([])).encode())
        reply.headers = {'X-TauCeti-Checked-Revision': '20'}
        state = State('org/repo')
        with patch('urllib.request.urlopen', return_value=reply):
            result = state.query('issue_comments', number=7)
        self.assertEqual(result['revision'], 10)
        self.assertEqual(result['checked_revision'], 20)

    def test_cold_repair_demand_is_coalesced_and_bounded_across_the_batch(self):
        state = State('org/repo', token='client')
        missing = dict(version=1, repository='org/repo', operation='pr', status='unavailable',
                       complete=False, revision=1, reason='coverage_unavailable')
        with patch.object(state, '_get', return_value=missing) as get:
            for number in list(range(1, REPAIR_BUDGET + 11))+[1, 2]:
                with self.assertRaises(Unavailable):
                    state.query('pr', number=number)
        self.assertEqual(state.stats['repair_demands'], REPAIR_BUDGET)
        self.assertEqual(sum(c.kwargs.get('_observe_only') is True for c in get.call_args_list), REPAIR_BUDGET + 12)
        self.assertEqual(sum('_observe_only' not in c.kwargs for c in get.call_args_list), REPAIR_BUDGET)

    def test_transport_outage_is_coordinated_without_repeated_requests(self):
        state = State('org/repo')
        with patch('urllib.request.urlopen', side_effect=OSError('secret URL')) as request:
            for _ in range(10):
                with self.assertRaises(Unavailable) as caught:
                    state.query('pr', number=7)
                self.assertNotIn('secret', str(caught.exception))
        request.assert_called_once()

    def test_a_reply_cut_short_or_garbled_is_a_transport_failure(self):
        for error in (http.client.IncompleteRead(b'{'), http.client.BadStatusLine('secret')):
            state = State('org/repo')
            with self.subTest(error=type(error).__name__), patch('urllib.request.urlopen', side_effect=error):
                with self.assertRaises(Unavailable) as caught:
                    state.query('pr', number=7)
                self.assertEqual(caught.exception.reason, 'transport_' + type(error).__name__)
                self.assertGreater(state.transport_hold, 0)

    def shed(self, code=503, retry_after=None):
        headers = {} if retry_after is None else {'Retry-After': str(retry_after)}
        return urllib.error.HTTPError('https://state.invalid/v1/query?secret', code, 'Service Unavailable',
                                      headers, io.BytesIO(b'{"error":"storage_unavailable"}'))

    @staticmethod
    def raising(make):
        def urlopen(*args, **kwargs):
            raise make()
        return urlopen

    def test_shed_read_is_retried_without_holding_the_batch(self):
        state = State('org/repo', token='secret')
        replies = [self.shed(), self.shed(502), io.BytesIO(json.dumps(page([{'id': '1'}])).encode())]
        with patch('urllib.request.urlopen', side_effect=replies) as request, \
             patch('tauceti_tools.github_state.time.sleep') as sleep:
            result = state.query('issue_comments', number=7)
        self.assertEqual(result['data'], [{'id': '1'}])
        self.assertEqual(request.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(state.stats['retries'], 2)
        self.assertEqual(state.transport_hold, 0)

    def test_persistent_shedding_sets_the_shared_hold_with_the_status(self):
        state = State('org/repo', token='secret')
        with patch('urllib.request.urlopen', side_effect=self.raising(self.shed)) as request, \
             patch('tauceti_tools.github_state.time.sleep'):
            with self.assertRaises(Unavailable) as caught:
                state.query('pr', number=7)
            self.assertEqual(caught.exception.reason, 'transport_HTTP503')
            self.assertNotIn('secret', str(caught.exception))
            with self.assertRaisesRegex(Unavailable, 'transport_hold'):
                state.query('pr', number=8)
        self.assertEqual(request.call_count, 4)

    def test_long_retry_after_or_other_errors_hold_without_retrying(self):
        for error, reason in [(lambda: self.shed(429, 60), 'transport_HTTP429'),
                              (lambda: self.shed(401), 'transport_HTTP401')]:
            state = State('org/repo', token='secret')
            with self.subTest(reason=reason), \
                 patch('urllib.request.urlopen', side_effect=self.raising(error)) as request, \
                 patch('tauceti_tools.github_state.time.sleep') as sleep:
                with self.assertRaises(Unavailable) as caught:
                    state.query('pr', number=7)
                self.assertEqual(caught.exception.reason, reason)
                request.assert_called_once()
                sleep.assert_not_called()
                self.assertGreater(state.transport_hold, 0)


if __name__ == '__main__':
    unittest.main()
