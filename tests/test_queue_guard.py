import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from tauceti_tools import queue_guard as guard


class QueueGuard(unittest.TestCase):
    def setUp(self):
        self.status = dict(schema="tauceti-queue.status/v1", repository=guard.REPO, canonical_branch="main",
                           generated_at=datetime.now(timezone.utc).isoformat(), service=dict(controller="running"),
                           head=dict(id=1, size=1, members=[dict(number=1)]),
                           open_batches=[dict(id=2, size=1)], open_batch=dict(id=2, size=1, members=[dict(number=2)]),
                           emergency=dict(queued=[], batch=None), external_head=None, pending_input_numbers=[5],
                           waiting=dict(count=1, inputs=[dict(number=5)]))
        self.active = dict(schema="tauceti-bors.observation/v1", repo=guard.REPO, base="main",
                           handoff=dict(observed_at=self.status["generated_at"]),
                           requested_batch=None, held=[], batch_ids=[2, 1],
                           batches=[dict(id=i, base="main", members=[dict(pr=i)]) for i in [2, 1]])
        self.head = "a" * 40

    def snapshot(self):
        with patch.object(guard, "_read", side_effect=[self.status, self.active]) as read:
            result = guard.snapshot()
        self.assertEqual(read.call_args_list[0].args, (guard.STATUS,))
        return result

    def test_batch_and_waiting_membership(self):
        result = self.snapshot()
        for pr in (1, 2, 5, True, 0):
            self.assertFalse(result.available(pr, self.head))
        self.assertTrue(result.available(7, self.head))
        self.assertFalse(result.available(7, ""))
        with patch.object(guard.time, "monotonic", return_value=result.expires):
            self.assertFalse(result.available(7, self.head))

    def test_unchanged_batch_ids_do_not_imply_unchanged_members(self):
        self.status["head"]["members"] = [dict(number=7)]
        self.status["open_batch"]["members"].append(dict(number=8))
        self.status["open_batch"]["size"] = self.status["open_batches"][0]["size"] = 2
        result = self.snapshot()
        for pr in (1, 2, 7, 8):
            self.assertFalse(result.available(pr, self.head))
        self.assertTrue(result.available(9, self.head))
        self.active["handoff"]["observed_at"] = "2025-01-01T10:00:00Z"
        self.assertFalse(self.snapshot().available(9, self.head))

    def test_no_head_or_open_batch(self):
        self.status.update(head=None, open_batch=None, open_batches=[])
        self.active.update(batches=[], batch_ids=[])
        self.assertTrue(self.snapshot().available(7, self.head))

    def test_worker_and_label_retry_require_the_current_episode(self):
        bot = {"__typename": "Bot", "login": "tauceti-review-bot"}
        body = ("Merge-queue recovery for head `aaaaaaa`: stale import after a clean merge.\n"
                f"<!--tauceti-import-repair:v1 {self.head}-->\n<!--tauceti-import-base:v1 {'b' * 40}-->")
        comment = {"__typename": "IssueComment", "body": body, "author": bot}
        label = {"name": "needs-rebase"}
        add = {"__typename": "LabeledEvent", "actor": bot, "label": label}
        remove = {"__typename": "UnlabeledEvent", "label": label}
        events = [comment]
        labels = []
        pr = dict(number=7, state="OPEN", isDraft=False, headRefOid=self.head, baseRefName="main", baseRefOid="b" * 40,
                  mergeable="MERGEABLE", labels=dict(nodes=labels, pageInfo=dict(hasNextPage=False)),
                  timelineItems=dict(nodes=events))
        self.assertTrue(guard.label_state(pr, 7, self.head, retry=True))
        events.append(add)
        labels.append(label)
        self.assertTrue(guard.label_state(pr, 7, self.head, worker_base="b" * 40))
        with patch.dict(pr, baseRefOid="c" * 40):
            self.assertFalse(guard.label_state(pr, 7, self.head, worker_base="b" * 40))
            self.assertFalse(guard.label_state(pr, 7, self.head, worker_base="c" * 40))
        events.append(remove)
        labels.clear()
        self.assertFalse(guard.label_state(pr, 7, self.head, retry=True))
        events.append(add)
        labels.append(label)
        self.assertFalse(guard.label_state(pr, 7, self.head, worker_base="b" * 40))

    def test_emergencies_bypass_ordinary_waiting(self):
        self.status["emergency"] = dict(queued=[dict(number=7)], batch=dict(number=8))
        snap = self.snapshot()
        self.assertFalse(snap.available(7, self.head))
        self.assertFalse(snap.available(8, self.head))
        self.assertTrue(snap.available(9, self.head))

    def test_reserved_input_and_legacy_controller(self):
        self.status["pending_input_numbers"].append(7)
        self.assertFalse(self.snapshot().available(7, self.head))
        self.assertTrue(self.snapshot().available(9, self.head))
        self.status["pending_input_numbers"] = []
        self.assertFalse(self.snapshot().available(9, self.head))
        del self.status["pending_input_numbers"]
        self.assertFalse(self.snapshot().available(9, self.head))

    def test_running_external_head_during_cutover(self):
        self.status["external_head"] = dict(state="running", pending_members=[7])
        self.assertFalse(self.snapshot().available(7, self.head))
        self.assertFalse(self.snapshot().available(9, self.head))
        self.status["external_head"]["state"] = "unknown"
        self.assertFalse(self.snapshot().available(7, self.head))
        self.status["external_head"]["state"] = "released"
        self.assertTrue(self.snapshot().available(7, self.head))

    def test_incomplete_or_inconsistent(self):
        for state, changes in [
                (self.status, dict(snapshot=True, stale_seconds=300)),
                (self.status, dict(snapshot=True)),
                (self.status, dict(emergency=dict(queued=[], batch={"batch_id": 2}))),
                (self.status, dict(generated_at="2025-01-01T10:00:00Z")),
                (self.status, dict(service=dict(controller="paused"))),
                (self.status, dict(waiting=dict(count=2, inputs=[]))),
                (self.status, dict(head=None)),
                (self.status, dict(head=dict(id=1, size=1, members=[]))),
                (self.status, dict(open_batch=None)),
                (self.active, dict(handoff={})),
                (self.active, dict(batches=[])),
                (self.active, dict(held=[7])),
                (self.active, dict(batch_ids=[1])),
                (self.active, dict(repo="other")),
                (self.active, dict(schema="unknown"))]:
            with self.subTest(changes=changes), patch.dict(state, changes):
                self.assertFalse(self.snapshot().available(7, self.head))
        with patch.object(guard, "_read", side_effect=TimeoutError):
            self.assertFalse(guard.available(7, self.head))
