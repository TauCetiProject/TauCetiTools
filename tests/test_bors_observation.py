"""The queue observation fetch retries a slow or dropped read, within a bounded time.

`bors_train_identity.py` resolves a staging build's ref from one read of the queue's observation
feed, and a staging build whose read fails is not run. A busy queue can time out or drop one read,
so transient failures (connection errors, timeouts, truncated answers, HTTP 5xx) are retried, other
failures are not, and no attempt starts past the total budget.
"""

import http.client
import io
import json
import ssl
import sys
import unittest
import urllib.error
from pathlib import Path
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


class Socket:
    def __init__(self, raw):
        self.raw = raw

    def makefile(self, *_):
        return io.BytesIO(self.raw)


def real_response(raw):
    """An `http.client.HTTPResponse` reading `raw`, as `urlopen` returns one."""
    reply = http.client.HTTPResponse(Socket(raw), method='GET')
    reply.begin()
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
        for failure in (TimeoutError('timed out'),
                        urllib.error.URLError(ConnectionRefusedError()), ConnectionResetError(),
                        BrokenPipeError(), http_error(502), http_error(503)):
            with self.subTest(failure=type(failure).__name__):
                self.clock.sleeps.clear()
                result, calls, _ = self.fetch([failure, response()])
                self.assertEqual((result, calls), (OBSERVATION, 2))
                self.assertEqual(self.clock.sleeps, [bors_observation.RETRY_DELAYS[0]])

    def test_a_connection_closed_before_the_status_line_is_retried(self):
        for failure in (http.client.RemoteDisconnected('closed'),
                        urllib.error.URLError(http.client.RemoteDisconnected('closed'))):
            with self.subTest(failure=type(failure).__name__):
                result, calls, _ = self.fetch([failure, response()])
                self.assertEqual((result, calls), (OBSERVATION, 2))

    def test_a_redirected_admission_read_is_not_retried(self):
        def redirected(request, timeout):
            # What urllib's redirect handler leaves on the request before the target fails.
            request.redirect_dict = {request.full_url: 1}
            raise http_error(503)

        with mock.patch.object(bors_observation.urllib.request, 'urlopen', side_effect=redirected) as opened, \
                self.assertRaises(ValueError):
            bors_observation.observation_with_admission(7)
        self.assertEqual(opened.call_count, 1)

    def test_a_shorter_caller_budget_is_kept(self):
        with mock.patch.object(bors_observation.urllib.request, 'urlopen',
                               side_effect=[TimeoutError()] * 3) as opened, self.assertRaises(TimeoutError):
            bors_observation.observation(7, budget=5)
        self.assertEqual([call.kwargs['timeout'] for call in opened.call_args_list],
                         [5, 5 - bors_observation.RETRY_DELAYS[0]])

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

    def test_permanent_transport_failures_are_not_retried(self):
        certificate = urllib.error.URLError(ssl.SSLCertVerificationError('certificate verify failed'))
        for outcome in (certificate, http_error(600), http.client.LineTooLong('header line')):
            with self.subTest(outcome=type(outcome).__name__):
                result, calls, _ = self.fetch([outcome, response()])
                self.assertEqual(calls, 1)
                self.assertIsInstance(result, OSError if isinstance(outcome, http.client.HTTPException)
                                      else type(outcome))

    def test_a_short_body_that_still_parses_is_retried(self):
        short = response()
        short.__enter__.return_value.headers.get.return_value = '999999'
        result, calls, _ = self.fetch([short, response()])
        self.assertEqual((result, calls), (OBSERVATION, 2))

    def test_an_exhausted_incomplete_read_is_an_os_error(self):
        result, calls, _ = self.fetch([http.client.IncompleteRead(b'{')] * 3)
        self.assertEqual(calls, 3)
        self.assertIsInstance(result, OSError)
        self.assertIsInstance(result.__cause__, http.client.IncompleteRead)

    def test_real_responses_cut_short_are_retried(self):
        body = json.dumps(OBSERVATION).encode()
        fixed = b'HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%s' % (len(body) + 40, body)
        chunked = b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n%x\r\n%s\r\n' % (len(body), body)
        for raw in (fixed, chunked):
            with self.subTest(chunked=raw is chunked):
                result, calls, _ = self.fetch([real_response(raw), real_response(raw), response()])
                self.assertEqual((result, calls), (OBSERVATION, 3))

    def test_an_overslept_backoff_starts_no_attempt(self):
        def oversleep(seconds):
            self.clock.sleeps.append(seconds)
            self.clock.now += bors_observation.TOTAL_BUDGET

        with mock.patch.object(bors_observation.time, 'sleep', oversleep):
            result, calls, timeouts = self.fetch([TimeoutError(), response()])
        self.assertIsInstance(result, TimeoutError)
        self.assertEqual((calls, timeouts), (1, [bors_observation.ATTEMPT_TIMEOUT]))

    def test_each_attempt_is_a_fresh_request(self):
        requests = []

        def urlopen(request, timeout):
            requests.append(request)
            if len(requests) < 3:
                raise http_error(503)
            return response()

        with mock.patch.object(bors_observation.urllib.request, 'urlopen', side_effect=urlopen):
            self.assertEqual(bors_observation.observation(7), OBSERVATION)
        self.assertEqual(len({id(request) for request in requests}), 3)
        self.assertEqual({request.full_url for request in requests}, {requests[0].full_url})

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
