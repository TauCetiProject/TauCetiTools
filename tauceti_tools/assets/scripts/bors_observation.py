"""Shared fixed-authority, bounded bors observation and exact batch validation."""
import http.client
import json
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

REPO = "TauCetiProject/TauCeti"
OBSERVATION_ROOT = "https://bors.taucetiproject.org/repositories/1/active-batches"
MAX_BYTES = 2 * 1024 * 1024
ADMISSION_HEADER = "TauCeti-Admission"
FROZEN_ADMISSION = "frozen-accepted-head/v1"
# A busy queue can answer slowly or drop a connection; one such read must not fail a staging build.
# Each attempt gets at most ATTEMPT_TIMEOUT seconds per socket operation, transient failures
# (connection errors, timeouts, truncated answers, HTTP 5xx) are retried after RETRY_DELAYS, and no
# attempt starts past TOTAL_BUDGET seconds from the first, nor with a socket timeout longer than the
# time left. A socket timeout bounds each blocking operation rather than the whole request, so a
# trickling answer can still finish a little after TOTAL_BUDGET; callers' own deadlines allow for that.
ATTEMPT_TIMEOUT = 20
RETRY_DELAYS = (3, 8)
TOTAL_BUDGET = 85


class TruncatedObservation(OSError):
    """The answer ended before its declared length: a transport failure, retried like one."""


def _transient(error):
    if isinstance(error, urllib.error.HTTPError):
        return 500 <= error.code < 600
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(reason, ssl.SSLCertVerificationError):
        # A certificate the fixed authority does not present is not fixed by asking again.
        return False
    if isinstance(reason, http.client.HTTPException):
        # RemoteDisconnected (no status line) is both an HTTPException and a ConnectionResetError.
        return isinstance(reason, (http.client.IncompleteRead, http.client.RemoteDisconnected))
    return isinstance(reason, OSError)


def sha(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) is not None


def valid_observation(data, branch):
    return (isinstance(data, dict) and data.get("schema") == "tauceti-bors.observation/v1"
            and data.get("repo") == REPO and data.get("base") == branch)


def _observation(batch_id=None, branch="main", *, admission=False, budget=TOTAL_BUDGET):
    if not isinstance(branch, str) or not branch:
        raise ValueError("invalid bors branch")
    query = {"base": branch}
    if batch_id is not None:
        if type(batch_id) is not int or batch_id <= 0:
            raise ValueError("invalid bors batch ID")
        query["batch_id"] = batch_id
    url = OBSERVATION_ROOT + "?" + urllib.parse.urlencode(query)
    deadline = time.monotonic() + min(TOTAL_BUDGET, budget)
    for delay in (*RETRY_DELAYS, None):
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("bors observation time budget exhausted")
            # A fresh request each attempt: urllib records the redirects it followed on the request.
            request = urllib.request.Request(url, headers={
                "Cache-Control": "no-cache", "User-Agent": "TauCetiBorsObservation/1.0"
            })
            return _fetch(request, branch, admission, min(ATTEMPT_TIMEOUT, remaining))
        except Exception as error:
            if admission and getattr(request, "redirect_dict", None):
                # urllib followed a redirect away from the fixed authority before this failure; the
                # admission read refuses redirects, so it does not go back to the target again.
                raise ValueError("redirected scope authority") from error
            if delay is None or not _transient(error) or time.monotonic() + delay >= deadline:
                if isinstance(error, http.client.HTTPException):
                    # Callers treat an unavailable authority as OSError; keep the cause.
                    raise OSError(f"bors observation transport failure: {type(error).__name__}") from error
                raise
        time.sleep(delay)


def _fetch(request, branch, admission, timeout):
    with urllib.request.urlopen(request, timeout=timeout) as response:
        capability = None
        if admission:
            if response.geturl() != request.full_url:
                raise ValueError("redirected scope authority")
            values = response.headers.get_all(ADMISSION_HEADER, [])
            if len(values) > 1:
                raise ValueError("ambiguous admission authority")
            if values == [FROZEN_ADMISSION]:
                capability = FROZEN_ADMISSION
        raw = response.read(MAX_BYTES + 1)
        headers = getattr(response, "headers", None)
        declared = headers.get("Content-Length") if headers is not None else None
    if len(raw) > MAX_BYTES:
        raise ValueError("bors observation exceeds bound")
    if isinstance(declared, str) and declared.strip().isdigit() and int(declared) != len(raw):
        # A bounded read returns short, without an error, when the connection closes early.
        raise TruncatedObservation(f"bors observation truncated: {len(raw)} of {declared} bytes")
    data = json.loads(raw)
    if not valid_observation(data, branch):
        raise ValueError("incorrectly scoped bors observation")
    return (data, capability) if admission else data


def observation(batch_id=None, branch="main", *, budget=TOTAL_BUDGET):
    """`budget` (seconds) shortens the retry budget for a caller with less time left."""
    return _observation(batch_id, branch, budget=budget)


def observation_with_admission(batch_id=None, branch="main"):
    """Capability comes only from the same fixed-authority HTTPS response.

    It is deliberately separate from JSON: no body field can enable it. Legacy
    Bors (or a proxy dropping the header) keeps the stricter mutable-PR policy.
    """
    return _observation(batch_id, branch, admission=True)


def requested_batch(data, head, base, *, batch_id, branch="main"):
    if (not sha(head) or not sha(base) or not valid_observation(data, branch)
            or type(batch_id) is not int or batch_id <= 0):
        raise ValueError("invalid bors dispatch identity")
    batch = data.get("requested_batch")
    if (not isinstance(batch, dict) or type(batch.get("id")) is not int
            or batch.get("id") != batch_id or batch.get("state") != "running"
            or batch.get("base") != branch or batch.get("head_sha") != head
            or batch.get("base_sha") != base):
        raise ValueError("stale or mismatched bors dispatch")
    return batch
