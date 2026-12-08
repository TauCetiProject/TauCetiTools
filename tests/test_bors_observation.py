"""The queue observation fetch retries a slow or dropped read, within a bounded time.

`bors_train_identity.py` resolves a staging build's ref from one read of the queue's observation
feed, and a staging build whose read fails is not run. A busy queue can time out or drop one read,
so transient failures (connection errors, timeouts, HTTP 5xx) are retried, other failures are not,
and every attempt finishes within the total budget.
"""

import io
import json
from pathlib import Path
import socket
import sys
import unittest
import urllib.error
from unittest import mock

SCRIPTS = Path(__file__).parents[1] / 'tauceti_tools/assets/scripts'
# Only for these imports: left on the path, the scripts' own test_*.py would shadow this directory's
# for the rest of `unittest discover`.
sys.path.insert(0, str(SCRIPTS))
try:
    import bors_observation
    import bors_train_identity
finally:
    sys.path.remove(str(SCRIPTS))

HEAD, BASE = 'a' * 40, 'b' * 40
BATCH = dict(id=7, base='main', state='running', head_sha=HEAD, base_sha=BASE)
OBSERVATION = dict(schema='tauceti-bors.observation/v1', repo='TauCetiProject/TauCeti', base='main',
                   requested_batch=BATCH)


class Clock:
    """A monotonic clock that `sleep` and slow attempts advance, so nothing really waits."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def response(body=OBSERVATION):
    reply = mock.MagicMock()
    reply.__enter__.return_value.read.return_value = json.dumps(body).encode()
    return reply


ERRORS = []


def http_error(code):
    error = urllib.error.HTTPError(bors_observation.OBSERVATION_ROOT, code, 'error', {}, io.BytesIO(b''))
    ERRORS.append(error)
    return error


def tearDownModule():
    for error in ERRORS:
        error.close()


class Retries(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        for name in ('monotonic', 'sleep'):
            patcher = mock.patch.object(bors_observation.time, name, getattr(self.clock, name))
            patcher.start()
            self.addCleanup(patcher.stop)

    def fetch(self, outcomes, *, cost=0.0):
        """`observation(7)` against `urlopen` answering `outcomes` in turn; each attempt takes `cost` s."""
        timeouts = []

        def urlopen(request, timeout):
            timeouts.append(timeout)
            self.clock.now += cost
            outcome = outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        with mock.patch.object(bors_observation.urllib.request, 'urlopen', side_effect=urlopen) as opened:
            try:
                return bors_observation.observation(7), opened.call_count, timeouts
            except Exception as error:  # noqa: BLE001 - the test inspects what escaped
                return error, opened.call_count, timeouts

    def test_a_first_answer_is_one_request(self):
        result, calls, timeouts = self.fetch([response()])
        self.assertEqual((result, calls, timeouts), (OBSERVATION, 1, [bors_observation.ATTEMPT_TIMEOUT]))
        self.assertEqual(self.clock.sleeps, [])

    def test_transient_failures_are_retried(self):
        for failure in (TimeoutError('timed out'), socket.timeout('timed out'),
                        urllib.error.URLError(ConnectionRefusedError()), ConnectionResetError(),
                        BrokenPipeError(), http_error(502), http_error(503)):
            with self.subTest(failure=type(failure).__name__):
                self.clock.sleeps.clear()
                result, calls, _ = self.fetch([failure, response()])
                self.assertEqual((result, calls), (OBSERVATION, 2))
                self.assertEqual(self.clock.sleeps, [bors_observation.RETRY_DELAYS[0]])

    def test_three_attempts_at_most(self):
        result, calls, _ = self.fetch([TimeoutError(), TimeoutError(), TimeoutError(), response()])
        self.assertIsInstance(result, TimeoutError)
        self.assertEqual(calls, 3)
        self.assertEqual(self.clock.sleeps, list(bors_observation.RETRY_DELAYS))

    def test_answers_and_refusals_are_not_retried(self):
        wrong = dict(OBSERVATION, repo='other/repo')
        for outcome, kind in ((http_error(404), urllib.error.HTTPError), (http_error(403), urllib.error.HTTPError),
                              (response(wrong), ValueError)):
            with self.subTest(kind=kind.__name__, outcome=outcome):
                result, calls, _ = self.fetch([outcome, response()])
                self.assertIsInstance(result, kind)
                self.assertEqual(calls, 1)

    def test_attempts_that_time_out_stay_within_the_budget(self):
        start = self.clock.now
        result, calls, timeouts = self.fetch([TimeoutError()] * 3, cost=bors_observation.ATTEMPT_TIMEOUT)
        self.assertIsInstance(result, TimeoutError)
        self.assertEqual(calls, 3)
        self.assertTrue(all(0 < t <= bors_observation.ATTEMPT_TIMEOUT for t in timeouts), timeouts)
        self.assertLessEqual(self.clock.now - start, bors_observation.TOTAL_BUDGET)
        self.assertLess(bors_observation.TOTAL_BUDGET, 90)

    def test_no_retry_starts_that_the_budget_cannot_hold(self):
        start = self.clock.now
        result, calls, timeouts = self.fetch([TimeoutError()] * 3, cost=40)
        self.assertIsInstance(result, TimeoutError)
        self.assertEqual(calls, 2)
        self.assertLessEqual(timeouts[-1], bors_observation.TOTAL_BUDGET - (40 + bors_observation.RETRY_DELAYS[0]))
        self.assertLessEqual(self.clock.now - start, bors_observation.TOTAL_BUDGET)

    def test_admission_reads_retry_too(self):
        reply = response()
        reply.__enter__.return_value.geturl.return_value = (
            bors_observation.OBSERVATION_ROOT + '?base=main&batch_id=7')
        reply.__enter__.return_value.headers.get_all.return_value = [bors_observation.FROZEN_ADMISSION]
        with mock.patch.object(bors_observation.urllib.request, 'urlopen',
                               side_effect=[ConnectionResetError(), reply]) as opened:
            data, capability = bors_observation.observation_with_admission(7)
        self.assertEqual((data, capability, opened.call_count),
                         (OBSERVATION, bors_observation.FROZEN_ADMISSION, 2))

    def test_the_identity_step_survives_one_timeout(self):
        argv = ['bors_train_identity.py', '--head', HEAD, '--base', BASE, '--batch-id', '7', '--branch', 'main']
        stdout = io.StringIO()
        with mock.patch.object(bors_observation.urllib.request, 'urlopen',
                               side_effect=[TimeoutError('timed out'), response()]), \
                mock.patch.object(sys, 'argv', argv), mock.patch.object(sys, 'stdout', stdout):
            self.assertEqual(bors_train_identity.main(), 0)
        self.assertEqual(stdout.getvalue(), 'staging\n')


if __name__ == '__main__':
    unittest.main()
