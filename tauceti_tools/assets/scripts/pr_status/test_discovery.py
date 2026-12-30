"""Incremental discovery never substitutes workflow history for status events."""

import copy
import unittest
from unittest.mock import Mock, patch

import discovery
import shared
from tauceti_tools.github_state import Unavailable


class DiscoveryTests(unittest.TestCase):
    def checkpoint(self):
        return dict(shared_discovery=dict(revision=10, heads={'7': 'a'*40, '8': 'b'*40},
                                          policy='pin', repair_after=0), decisions={})

    def test_status_and_deleted_scoreboard_changes_coalesce_same_pr(self):
        state, checkpoint = Mock(), self.checkpoint()
        state.changes.return_value = 13, [dict(kind='status_context', id='a'*40+':build'),
                                         dict(kind='issue_comments', id='42', parent='7', tombstone=1)]
        self.assertEqual(discovery.discover(state, checkpoint, 'pin', repair_limit=0), ([7], []))
        self.assertEqual(checkpoint['shared_discovery']['revision'], 13)
        state.query.assert_not_called()

    def test_only_kinds_the_check_reads_queue_a_pr(self):
        def found(row):
            state, checkpoint = Mock(), self.checkpoint()
            state.changes.return_value = 11, [row]
            result = discovery.discover(state, checkpoint, 'pin', repair_limit=0)
            self.assertEqual(checkpoint['shared_discovery']['revision'], 11)
            state._get.assert_not_called()  # No reseed.
            return result
        for row in [dict(kind='pr', id='7'),
                    dict(kind='issue_comments', id='42', parent='7'),
                    dict(kind='status_context', id='a'*40+':build'),
                    dict(kind='statuses', id='statuses:{"sha": "%s"}' % ('a'*40)),
                    dict(kind='collection', id='pr:{"number": 7}'),
                    dict(kind='collection', id='issue_comments:{"number": 7}'),
                    dict(kind='collection', id='statuses:{"sha": "%s"}' % ('a'*40))]:
            with self.subTest(row=row):
                self.assertEqual(found(row), ([7], []))
        for kind in ('reviews', 'review_comments', 'review_threads', 'files'):
            for row in [dict(kind=kind, id='42', parent='7'), dict(kind=kind, id='42', parent=None, tombstone=1),
                        dict(kind='collection', id=kind+':{"number": 7}')]:
                with self.subTest(row=row):
                    self.assertEqual(found(row), ([], []))

    def test_a_comment_without_its_parent_still_reseeds(self):
        state, checkpoint = Mock(), self.checkpoint()
        state.changes.return_value = 11, [dict(kind='issue_comments', id='42', parent=None, tombstone=1)]
        state._get.return_value = dict(revision=100)
        state.query.return_value = dict(data=[dict(number=9, headRefOid='c'*40)])
        self.assertEqual(discovery.discover(state, checkpoint, 'pin', repair_limit=0), ([], [9]))

    def test_failed_discovery_cannot_advance_watermark(self):
        state, checkpoint = Mock(), self.checkpoint()
        before = copy.deepcopy(checkpoint)
        state.changes.side_effect = Unavailable('transport_hold')
        with self.assertRaises(Unavailable):
            discovery.discover(state, checkpoint, 'pin')
        self.assertEqual(checkpoint, before)

    def test_lost_journal_rebuilds_from_complete_inventory(self):
        state, checkpoint = Mock(), self.checkpoint()
        state.changes.side_effect = Unavailable('change_log_gap')
        state._get.return_value = dict(revision=100)
        state.query.return_value = dict(data=[dict(number=9, headRefOid='c'*40)])
        self.assertEqual(discovery.discover(state, checkpoint, 'pin'), ([], [9]))
        self.assertEqual(checkpoint['shared_discovery']['revision'], 100)
        self.assertEqual(checkpoint['shared_discovery']['heads'], {'9': 'c'*40})

    def test_inventory_grace_cannot_advance_past_unobserved_events(self):
        state, checkpoint = Mock(), {}
        state._get.return_value = dict(revision=100)
        state.query.return_value = dict(revision=95, data=[dict(number=7, headRefOid='a'*40)])
        discovery.discover(state, checkpoint, 'pin', repair_limit=0)
        self.assertEqual(checkpoint['shared_discovery']['revision'], 95)
        state.changes.return_value = 101, [dict(revision=97, kind='pr', id='8')]
        self.assertEqual(discovery.discover(state, checkpoint, 'pin', repair_limit=0), ([8], []))

    def test_a_main_move_queues_no_pr_while_a_policy_change_queues_all(self):
        state, checkpoint = Mock(), self.checkpoint()
        state.changes.return_value = 11, [dict(kind='refs', id='refs/heads/main')]
        self.assertEqual(discovery.discover(state, checkpoint, 'pin', repair_limit=0), ([], []))
        self.assertEqual(checkpoint['shared_discovery']['revision'], 11)
        state.changes.return_value = 11, []
        self.assertEqual(discovery.discover(state, checkpoint, 'new-pin', repair_limit=0), ([], [7, 8]))
        self.assertEqual(checkpoint['shared_discovery']['policy'], 'new-pin')

    def test_a_policy_change_keeps_own_activity_direct(self):
        state, checkpoint = Mock(), self.checkpoint()
        checkpoint['shared_discovery']['repair_after'] = 7
        state.changes.return_value = 14, [dict(kind='issue_comments', id='5', parent='8')]
        self.assertEqual(discovery.discover(state, checkpoint, 'new-pin', repair_limit=0), ([8], [7]))
        state.changes.assert_called_once_with(10)
        state.query.assert_not_called()
        self.assertEqual(checkpoint['shared_discovery'],
                         dict(revision=14, heads={'7': 'a'*40, '8': 'b'*40}, policy='new-pin', repair_after=0))

    def test_a_policy_change_over_a_lost_journal_still_reseeds(self):
        state, checkpoint = Mock(), self.checkpoint()
        state.changes.side_effect = Unavailable('change_log_gap')
        state._get.return_value = dict(revision=100)
        state.query.return_value = dict(data=[dict(number=9, headRefOid='c'*40)])
        self.assertEqual(discovery.discover(state, checkpoint, 'new-pin'), ([], [9]))
        self.assertEqual(checkpoint['shared_discovery']['policy'], 'new-pin')

    def test_a_full_sweep_reseeds_under_an_unchanged_policy(self):
        state, checkpoint = Mock(), self.checkpoint()
        state._get.return_value = dict(revision=20)
        state.query.return_value = dict(data=[dict(number=7, headRefOid='a'*40)])
        self.assertEqual(discovery.discover(state, checkpoint, 'pin', full=True, repair_limit=0), ([], [7]))
        state.changes.assert_not_called()

    def test_rotating_repairs_and_time_expiry_retain_coverage(self):
        state, checkpoint = Mock(), self.checkpoint()
        state.changes.return_value = 10, []
        self.assertEqual(discovery.discover(state, checkpoint, 'pin', repair_limit=1), ([], [7]))
        self.assertEqual(discovery.discover(state, checkpoint, 'pin', repair_limit=1), ([], [8]))
        checkpoint['decisions'] = {'8': {'valid_until': 0}}
        self.assertEqual(discovery.discover(state, checkpoint, 'pin', repair_limit=1), ([], [7, 8]))

    def stored(self, number, *, at, branch='math', labels=(), comments=()):
        """The checkpoint record of a decision on PR ``number`` stored at time ``at``."""
        pr = dict(number=number, head=dict(ref=branch), labels=[dict(name=name) for name in labels])
        with patch.object(shared.time, 'time', return_value=at):
            return dict(valid_until=shared.valid_until(pr, comments, 'org/repo'))

    def test_a_main_move_adds_nothing_to_expiry_and_rotation(self):
        state, checkpoint, now, hour = Mock(), self.checkpoint(), 1_800_000_000, 3600
        checkpoint['shared_discovery'].update(repair_after=9, heads={str(n): f'{n:040x}' for n in range(7, 12)})
        checkpoint['decisions'] = {'7': self.stored(7, at=now-2*hour), '8': self.stored(8, at=now-14*hour),
                                   '9': self.stored(9, at=now-2*hour), '10': self.stored(10, at=now-2*hour),
                                   '11': self.stored(11, at=now-9*hour)}
        state.changes.return_value = 11, [dict(kind='refs', id='refs/heads/main')]
        reasons = {}
        with patch.object(discovery.time, 'time', return_value=now):
            self.assertEqual(discovery.discover(state, checkpoint, 'pin', repair_limit=1, reasons=reasons),
                             ([], [8, 10]))
        self.assertEqual(reasons, {8: 'expiry', 10: 'rotation'})

    def test_a_self_tested_bump_is_queued_by_every_run(self):
        state, checkpoint, now = Mock(), self.checkpoint(), 1_800_000_000
        state.changes.return_value = 10, []
        for run in range(3):
            checkpoint['decisions'] = {'7': self.stored(7, at=now, branch='bump-mathlib/x', labels=['self-tested']),
                                       '8': self.stored(8, at=now, labels=['self-tested'])}
            with self.subTest(run=run), patch.object(discovery.time, 'time', return_value=now+120):
                self.assertEqual(discovery.discover(state, checkpoint, 'pin', repair_limit=0), ([], [7]))
            now += 120

    def test_a_pr_row_beside_a_main_move_is_that_prs_own_activity(self):
        state, checkpoint, reasons = Mock(), self.checkpoint(), {}
        state.changes.return_value = 12, [dict(kind='refs', id='refs/heads/main'), dict(kind='pr', id='8')]
        self.assertEqual(discovery.discover(state, checkpoint, 'pin', repair_limit=0, reasons=reasons), ([8], []))
        self.assertEqual(reasons, {8: 'own'})

    def test_own_activity_is_direct_beside_a_main_move(self):
        state, checkpoint = Mock(), self.checkpoint()
        checkpoint['shared_discovery']['heads']['9'] = 'c'*40
        state.changes.return_value = 12, [dict(kind='refs', id='refs/heads/main'),
                                         dict(kind='issue_comments', id='42', parent='8'),
                                         dict(kind='collection', id='statuses:' + '{"sha": "%s"}' % ('c'*40))]
        self.assertEqual(discovery.discover(state, checkpoint, 'pin', repair_limit=0), ([8, 9], []))


    def test_reasons_name_why_each_pr_was_queued(self):
        state, checkpoint = Mock(), self.checkpoint()
        checkpoint['shared_discovery']['heads'].update({'9': 'c'*40, '10': 'd'*40})
        checkpoint['decisions'] = {'9': {'valid_until': 0}}
        state.changes.return_value = 11, [dict(kind='issue_comments', id='5', parent='8')]
        reasons = {}
        discovery.discover(state, checkpoint, 'pin', repair_limit=1, reasons=reasons)
        self.assertEqual(reasons, {8: 'own', 9: 'expiry', 7: 'rotation'})
        state.changes.return_value = 12, [dict(kind='refs', id='refs/heads/main'),
                                         dict(kind='issue_comments', id='6', parent='8')]
        reasons = {}
        discovery.discover(state, checkpoint, 'pin', repair_limit=1, reasons=reasons)
        self.assertEqual(reasons, {8: 'own', 9: 'expiry'})

    def test_reasons_tell_a_policy_change_from_a_reseed(self):
        state, checkpoint = Mock(), self.checkpoint()
        state.changes.return_value = 11, []
        state._get.return_value = dict(revision=20)
        state.query.return_value = dict(data=[dict(number=7, headRefOid='a'*40)])
        reasons = {}
        discovery.discover(state, checkpoint, 'new-pin', repair_limit=0, reasons=reasons)
        self.assertEqual(set(reasons.values()), {'policy'})
        reasons = {}
        discovery.discover(state, {}, 'new-pin', repair_limit=0, reasons=reasons)
        self.assertEqual(reasons, {7: 'reseed'})

    def test_retained_numbers_absent_from_a_complete_inventory_are_stale(self):
        state, checkpoint = Mock(), self.checkpoint()
        # 802 is an issue and 900 a closed PR; 9 is open but missing from the heads.
        state.query.return_value = dict(revision=12, checked_revision=12,
                                        data=[dict(number=n, headRefOid=h*40) for n, h in
                                              ((7, 'a'), (8, 'b'), (9, 'c'))])
        self.assertEqual(discovery.stale(state, checkpoint, {7, 9, 802, 900}, 11), [802, 900])
        self.assertEqual(checkpoint['shared_discovery']['heads']['9'], 'c'*40)
        state.query.assert_called_once_with('open_prs')

    def test_stale_numbers_need_a_complete_inventory_newer_than_their_discovery(self):
        state, checkpoint = Mock(), self.checkpoint()
        state.query.return_value = dict(revision=10, data=[])
        self.assertEqual(discovery.stale(state, checkpoint, {802}, 11), [])
        self.assertEqual(discovery.stale(state, checkpoint, {802}, None), [])
        state.query.side_effect = Unavailable('coverage_open_prs')
        self.assertEqual(discovery.stale(state, checkpoint, {802}, 9), [])
        # Retained numbers that are all open heads need no inventory read.
        state.query.reset_mock()
        self.assertEqual(discovery.stale(state, checkpoint, {7, 8}, 9), [])
        state.query.assert_not_called()


if __name__ == '__main__':
    unittest.main()
