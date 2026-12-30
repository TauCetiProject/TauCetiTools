"""Readiness adapter coherence and invalidation regressions."""

import copy
import io
import json
import time
import unittest
import urllib.error
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import shared
from labels import STATUS_LABELS
from shared import Evidence, State, Unavailable, affects, decision_key, normalized_pr

HEADER = dict(number=7, state='OPEN', isDraft=False, headRefOid='a'*40, headRefName='math',
              baseRefName='main', baseRefOid='b'*40, author={'login': 'peer'}, labels=[],
              headRepositoryOwner={'login': 'org'}, headRepository={'name': 'repo'}, mergeable='MERGEABLE')


class EvidenceTests(unittest.TestCase):
    def state(self, revisions=(10, 10, 10)):
        state = Mock()
        state.query.side_effect = [dict(revision=revisions[0], data=copy.deepcopy(HEADER)),
                                   dict(revision=revisions[0], data=[{'ref': 'refs/heads/main', 'object': {'sha': 'b'*40}}]),
                                   dict(revision=revisions[1], data=[{'id': '1', 'body': 'review'}]),
                                   dict(revision=revisions[2], data=[{'context': 'build', 'state': 'SUCCESS'}])]
        state.changes.return_value = 12, []
        return state

    def test_binds_status_query_to_header_head_and_retains_comment_bodies(self):
        state = self.state()
        pr, comments, statuses = Evidence('org/repo', state=state).read(7)
        self.assertEqual(pr['head']['sha'], 'a'*40)
        self.assertEqual(pr['base'], {'ref': 'main', 'sha': 'b'*40})
        self.assertEqual(comments, [{'id': '1', 'body': 'review'}])
        self.assertEqual(statuses, {'build': 'success'})
        state.query.assert_called_with('statuses', sha='a'*40)
        state.changes.assert_not_called()

    def test_deleted_scoreboard_and_head_changes_defer_mixed_evidence(self):
        for row in [dict(kind='issue_comments', id='1', parent='7', tombstone=1),
                    dict(kind='pr', id='7'),
                    dict(kind='collection', id='issue_comments:{"number":7}')]:
            state = self.state((10, 11, 12))
            state.changes.return_value = 12, [row]
            with self.subTest(row=row), self.assertRaisesRegex(Unavailable, 'concurrent_readiness_input'):
                Evidence('org/repo', state=state).read(7)

    def test_final_header_fence_catches_status_change_after_initial_snapshot(self):
        state = self.state((10, 11, 12))
        evidence = Evidence('org/repo', state=state)
        evidence.read(7)
        state.query.side_effect = [dict(revision=14, data=copy.deepcopy(HEADER))]
        state.changes.return_value = 14, [dict(revision=13, kind='status_context', id='a'*40+':build')]
        with self.assertRaisesRegex(Unavailable, 'concurrent_readiness_input'):
            evidence.read(7, comments=False)

    def test_unrelated_pr_activity_does_not_cause_starvation(self):
        state = self.state((10, 11, 12))
        state.changes.return_value = 12, [dict(kind='pr', id='8'),
                                        dict(kind='issue_comments', id='1', parent='8')]
        Evidence('org/repo', state=state).read(7)

    def test_every_resource_the_check_reads_affects_it(self):
        for row in [dict(kind='pr', id='7'),
                    dict(kind='issue_comments', id='1', parent='7'),
                    dict(kind='status_context', id='a'*40+':build'),
                    dict(kind='statuses', id='statuses:{"sha":"%s"}' % ('a'*40)),
                    dict(kind='refs', id='refs/heads/main'),
                    dict(kind='collection', id='pr:{"number":7}'),
                    dict(kind='collection', id='issue_comments:{"number":7}'),
                    dict(kind='collection', id='statuses:{"sha":"%s"}' % ('a'*40))]:
            with self.subTest(row=row):
                self.assertTrue(affects(row, 7, 'a'*40))

    def test_activity_the_check_never_reads_does_not_defer_it(self):
        for kind in ('reviews', 'review_comments', 'review_threads', 'files'):
            state = self.state((10, 11, 12))
            state.changes.return_value = 12, [dict(kind=kind, id='1', parent='7'),
                                              dict(kind=kind, id='2', parent=None, tombstone=1),
                                              dict(kind='collection', id=kind+':{"number":7}')]
            with self.subTest(kind=kind):
                Evidence('org/repo', state=state).read(7)

    def test_missing_parent_contract_is_unknown_including_retired_rows(self):
        for row in [dict(kind='issue_comments', id='1'), dict(kind='issue_comments', id='1', parent=None)]:
            with self.assertRaisesRegex(Unavailable, 'change_parent_contract'):
                affects(row, 7, 'a'*40)


class DecisionLifetimeTests(unittest.TestCase):
    NOW = 1_800_000_000

    def hours(self, number=7, *, branch='math', labels=(), comments=()):
        pr = dict(number=number, head=dict(ref=branch), labels=[dict(name=name) for name in labels])
        with patch.object(shared.time, 'time', return_value=self.NOW):
            return (shared.valid_until(pr, comments, 'org/repo') - self.NOW) / 3600

    def test_decisions_stored_together_expire_apart_within_ten_to_fourteen_hours(self):
        lifetimes = [self.hours(number) for number in range(70000, 70240)]
        self.assertEqual(len(set(lifetimes)), 240)
        self.assertTrue(all(10 <= hours <= 14 for hours in lifetimes), (min(lifetimes), max(lifetimes)))
        self.assertGreater(max(lifetimes) - min(lifetimes), 3.9)
        self.assertEqual(self.hours(70001), self.hours(70001))

    def test_one_constant_restores_the_hourly_expiry(self):
        with patch.object(shared, 'DECISION_HOURS', (1, 1)):
            self.assertEqual({self.hours(number) for number in range(1, 300)}, {1})

    def test_a_comments_expiry_shortens_the_lifetime_but_never_extends_it(self):
        def comment(hours):
            return dict(body='<!--x {"expires_at": %d}-->' % (self.NOW + hours*3600))
        self.assertEqual(self.hours(comments=[comment(5), comment(3)]), 3)
        self.assertEqual(self.hours(comments=[comment(48), comment(-1)]), self.hours())

    def test_only_a_self_tested_bump_expires_at_once(self):
        self.assertEqual(self.hours(branch='bump-mathlib/x', labels=['self-tested']), 0)
        self.assertGreaterEqual(self.hours(branch='bump-mathlib/x'), 10)
        self.assertGreaterEqual(self.hours(labels=['self-tested']), 10)

    def test_every_input_but_mains_tip_and_the_status_labels_changes_the_key(self):
        pr = normalized_pr(HEADER)
        inputs = dict(pr=pr, comments=[dict(id='1', body='review')], statuses={'build': 'success'},
                      merge_base='c'*40, policy=['pin', ['signer']])

        def key(**changed):
            return decision_key(**{**inputs, **changed}, lifecycle=STATUS_LABELS, repo='org/repo')
        same = dict(pr, base=dict(pr['base'], sha='d'*40), labels=[dict(name='awaiting-review')])
        self.assertEqual(key(pr=same), key())
        for changed in (dict(pr=dict(pr, labels=[dict(name='merge-conflict')])), dict(pr=dict(pr, mergeable=False)),
                        dict(pr=dict(pr, mergeable=None)), dict(pr=dict(pr, draft=True)),
                        dict(pr=dict(pr, head=dict(pr['head'], sha='e'*40))),
                        dict(pr=dict(pr, base=dict(pr['base'], ref='other'))), dict(comments=[]),
                        dict(statuses={'build': 'failure'}), dict(merge_base='f'*40),
                        dict(policy=['new', ['signer']]), dict(policy=['pin', ['signer', 'new']])):
            with self.subTest(changed=changed):
                self.assertNotEqual(key(**changed), key())


class MissingEvidenceTests(unittest.TestCase):
    def read(self, missing=(), *, failing=None, fail_demand=False, bad_demand=None, token='client', budget=150,
             state=None, **kwargs):
        """Read PR 7 without the ``missing`` resources, over a transport that breaks at ``failing``.

        Returns the reported reason (None for success), the reads and the repair requests,
        each in order, and the number of HTTP requests.
        """
        data = dict(pr=HEADER, issue_comments=[], statuses=[],
                    refs=[{'ref': 'refs/heads/main', 'object': {'sha': 'b'*40}}])
        reads, demands = [], []

        def urlopen(request, timeout):
            query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(request.full_url).query))
            operation, observing = query['operation'], request.has_header('X-tauceti-observe-only')
            (reads if observing else demands).append(operation)
            if operation == failing and observing is not fail_demand:
                raise OSError('down')
            if bad_demand is not None and operation == 'pr' and not observing:
                return io.BytesIO(bad_demand)  # Delivered, but not the object the client expects.
            row = dict(version=1, repository='org/repo', operation=operation, revision=10)
            row.update(dict(status='unavailable', complete=False) if operation in missing else
                       dict(status='ok', complete=True, coverage='complete', data=data[operation]))
            return io.BytesIO(json.dumps(row).encode())

        reason = None
        if state is None:
            state = State('org/repo', token=token)
            state.repair_budget = budget
        with patch('urllib.request.urlopen', side_effect=urlopen) as http:
            try:
                Evidence('org/repo', state=state).read(7, **kwargs)
            except Unavailable as error:
                reason = error.reason
        return reason, reads, demands, http.call_count

    def test_missing_comments_and_statuses_are_requested_in_one_read(self):
        self.assertEqual(self.read(['issue_comments', 'statuses']),
                         ('coverage_issue_comments', ['pr', 'refs', 'issue_comments', 'statuses'],
                          ['issue_comments', 'statuses'], 6))

    def test_a_missing_header_also_requests_the_comments(self):
        self.assertEqual(self.read(['pr', 'issue_comments']),
                         ('coverage_pr', ['pr', 'issue_comments'], ['pr', 'issue_comments'], 4))

    def test_one_missing_resource_keeps_its_reason_and_is_the_only_request(self):
        for operation, reads in [('pr', ['pr', 'issue_comments']),
                                 ('issue_comments', ['pr', 'refs', 'issue_comments', 'statuses']),
                                 ('statuses', ['pr', 'refs', 'issue_comments', 'statuses'])]:
            with self.subTest(operation=operation):
                self.assertEqual(self.read([operation]),
                                 ('coverage_' + operation, reads, [operation], len(reads) + 1))

    def test_no_second_read_when_it_cannot_request_anything(self):
        for missing, reads in [(['pr', 'issue_comments'], ['pr']),
                               (['issue_comments', 'statuses'], ['pr', 'refs', 'issue_comments'])]:
            with self.subTest(missing=missing):
                self.assertEqual(self.read(missing, budget=1),
                                 ('coverage_' + missing[0], reads, missing[:1], len(reads) + 1))
                self.assertEqual(self.read(missing, token=''), ('coverage_' + missing[0], reads, [], len(reads)))

    def test_a_read_that_needs_no_histories_does_not_request_them(self):
        missing = ['issue_comments', 'statuses']
        self.assertEqual(self.read(missing, preliminary=lambda pr: 'draft'), (None, ['pr'], [], 1))
        self.assertEqual(self.read(missing, comments=False), (None, ['pr', 'refs'], [], 2))
        self.assertEqual(self.read(['pr', *missing], comments=False), ('coverage_pr', ['pr'], ['pr'], 2))

    def test_a_transport_failure_is_reported_and_ends_the_reads(self):
        everything = ['pr', 'issue_comments', 'statuses']
        self.assertEqual(self.read(everything, failing='pr'), ('transport_OSError', ['pr'], [], 1))
        self.assertEqual(self.read(everything[1:], failing='issue_comments'),
                         ('transport_OSError', ['pr', 'refs', 'issue_comments'], [], 3))
        # On the second read too, so that the batch waits out the hold and checks the PR again.
        self.assertEqual(self.read(everything, failing='issue_comments'),
                         ('transport_OSError', ['pr', 'issue_comments'], ['pr'], 3))
        self.assertEqual(self.read(everything[1:], failing='statuses'),
                         ('transport_OSError', ['pr', 'refs', 'issue_comments', 'statuses'], ['issue_comments'], 5))
        # The hold set by a failed repair request stops the second read before it is sent.
        self.assertEqual(self.read(everything, failing='pr', fail_demand=True),
                         ('transport_OSError', ['pr'], ['pr'], 2))

    def test_a_repair_request_lost_in_transport_is_reported_whichever_resource_it_was_for(self):
        everything = ['pr', 'issue_comments', 'statuses']
        self.assertEqual(self.read(everything, failing='issue_comments', fail_demand=True),
                         ('transport_OSError', ['pr', 'issue_comments'], ['pr', 'issue_comments'], 4))
        self.assertEqual(self.read(['issue_comments', 'statuses'], failing='statuses', fail_demand=True),
                         ('transport_OSError', ['pr', 'refs', 'issue_comments', 'statuses'],
                          ['issue_comments', 'statuses'], 6))
        self.assertEqual(self.read(['statuses'], failing='statuses', fail_demand=True),
                         ('transport_OSError', ['pr', 'refs', 'issue_comments', 'statuses'], ['statuses'], 5))
        self.assertEqual(self.read(['pr'], failing='pr', fail_demand=True, comments=False),
                         ('transport_OSError', ['pr'], ['pr'], 2))

    def test_a_repair_request_lost_in_transport_is_sent_again_after_the_hold(self):
        everything, state = ['pr', 'issue_comments', 'statuses'], State('org/repo', token='client')
        self.assertEqual(self.read(everything, failing='pr', fail_demand=True, state=state),
                         ('transport_OSError', ['pr'], ['pr'], 2))
        state.transport_hold = 0  # The batch waits out the hold and checks the PR again.
        self.assertEqual(self.read(everything, state=state),
                         ('coverage_pr', ['pr', 'issue_comments'], ['pr', 'issue_comments'], 4))
        self.assertEqual(state.stats['repair_demands'], 2)

    def test_a_repair_request_lost_twice_is_not_sent_a_third_time(self):
        everything, state = ['pr', 'issue_comments', 'statuses'], State('org/repo', token='client')
        lost = dict(failing='pr', fail_demand=True, state=state)
        self.assertEqual(self.read(everything, **lost), ('transport_OSError', ['pr'], ['pr'], 2))
        state.transport_hold = 0
        # The second loss is not raised; the paired read meets the hold that it set.
        self.assertEqual(self.read(everything, **lost), ('transport_hold', ['pr'], ['pr'], 2))
        state.transport_hold = 0
        self.assertEqual(self.read(everything, **lost),
                         ('coverage_pr', ['pr', 'issue_comments'], ['issue_comments'], 3))
        self.assertEqual(state.stats['repair_demands'], 2)

    def test_a_repair_request_refused_by_the_hold_does_not_use_up_the_retry(self):
        everything, state = ['pr', 'issue_comments', 'statuses'], State('org/repo', token='client')
        for _ in range(3):  # Another worker's failure set the hold after this worker's read.
            state.transport_hold = time.monotonic() + 30
            with patch('urllib.request.urlopen') as http, self.assertRaises(Unavailable) as raised:
                state._demand('pr', dict(number=7))
            self.assertEqual((raised.exception.reason, http.call_count), ('transport_hold', 0))
        state.transport_hold = 0
        self.assertEqual(self.read(everything, state=state),
                         ('coverage_pr', ['pr', 'issue_comments'], ['pr', 'issue_comments'], 4))

    def test_repair_requests_stop_after_eight_are_lost_in_a_row(self):
        state = State('org/repo', token='client')

        def lose(numbers):
            for number in numbers:
                state.transport_hold = 0
                with patch('urllib.request.urlopen', side_effect=OSError('down')), self.assertRaises(Unavailable):
                    state._demand('pr', dict(number=number))

        lose(range(100, 107))
        state.transport_hold = 0
        self.assertEqual(self.read(['statuses'], state=state)[2], ['statuses'])  # One success resets the count.
        lose(range(200, 207))
        self.assertTrue(state.can_demand)
        lose([207])
        state.transport_hold = 0
        self.assertFalse(state.can_demand)
        with patch('urllib.request.urlopen') as http:
            state._demand('pr', dict(number=300))
        self.assertEqual(http.call_count, 0)
        # Reads go on; the PR waits for the next batch.
        self.assertEqual(self.read(['pr', 'issue_comments', 'statuses'], state=state), ('coverage_pr', ['pr'], [], 1))

    def test_a_repair_request_that_was_answered_badly_is_not_sent_again(self):
        everything = ['pr', 'issue_comments', 'statuses']
        for body in (b'[]', b'{', b'\xff', b''):
            with self.subTest(body=body):
                state = State('org/repo', token='client')
                # No hold either: the paired request goes out in the same check.
                self.assertEqual(self.read(everything, bad_demand=body, state=state),
                                 ('coverage_pr', ['pr', 'issue_comments'], ['pr', 'issue_comments'], 4))
                self.assertEqual((state.transport_hold, state.demand_failures, state.lost_demands), (0, 0, set()))
                self.assertEqual(self.read(everything, state=state), ('coverage_pr', ['pr', 'issue_comments'], [], 2))
                self.assertEqual(state.stats['repair_demands'], 2)

    def test_a_badly_answered_repair_request_ends_a_row_of_lost_ones(self):
        state = State('org/repo', token='client')
        state.demand_failures = 7
        with patch('urllib.request.urlopen', return_value=io.BytesIO(b'[]')):
            state._demand('pr', dict(number=7))
        self.assertEqual(state.demand_failures, 0)

    def test_a_repair_request_that_got_an_error_during_another_workers_hold_was_sent(self):
        state, sent = State('org/repo', token='client'), []

        def urlopen(request, timeout):
            if request.has_header('X-tauceti-observe-only'):
                raise OSError('down')
            sent.append(request)
            # Another worker's read fails, and sets the hold, while this request is on its way.
            with ThreadPoolExecutor(1) as pool:
                failure = pool.submit(state.query, 'pr', number=8).exception()
            self.assertEqual(failure.reason, 'transport_OSError')
            raise urllib.error.HTTPError(request.full_url, 503, 'Service Unavailable', {}, io.BytesIO())

        with patch('urllib.request.urlopen', side_effect=urlopen):
            with self.assertRaisesRegex(Unavailable, 'transport_HTTP503'):
                state._demand('pr', dict(number=7))
            self.assertEqual((len(sent), len(state.lost_demands), state.demand_failures), (1, 1, 1))
            for _ in range(3):
                state.transport_hold = 0
                state._demand('pr', dict(number=7))  # Sent once more, then counted and not repeated.
        self.assertEqual((len(sent), state.demand_failures, len(state.repair_demands)), (2, 2, 1))


if __name__ == '__main__':
    unittest.main()
