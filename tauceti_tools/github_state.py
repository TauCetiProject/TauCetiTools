"""Shared GitHub-state reads for Tools consumers, with explicit coverage.

An unavailable resource requests repair through the existing authenticated query
path. It never triggers a direct GitHub fallback in this client.
"""

from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

DEFAULT_URL = 'https://github-state.taucetiproject.org'
MAX_BYTES = 32 << 20
# The service sheds reads with 503 when its per-repository read queue is full
# (reported as storage_unavailable/database_unavailable) and answers 429, 502 or
# 504 under similar short overloads. These clear in seconds, so one request
# retries them a few times before the shared 30-second hold is set.
RETRY_STATUSES = frozenset({429, 502, 503, 504})
RETRY_DELAYS = (0.5, 1.5, 4.0)
MAX_RETRY_AFTER = 10.0
TRANSPORT_HOLD = 30.0
# Each lost repair request holds every worker for TRANSPORT_HOLD. After this many in a row
# (two rounds of four workers) the batch stops requesting and only reads.
DEMAND_FAILURE_LIMIT = 8
# Distinct repair requests per batch. Each one follows a read that found its resource missing,
# so the requests never outnumber the failed reads; the limit bounds the surge on the service.
REPAIR_BUDGET = 500
MAX_TRANSPORT_HOLD = 300.0


def _retry_after(error):
    """The server's Retry-After seconds, or None when absent or not a finite number."""
    try:
        value = float((error.headers or {}).get('Retry-After'))
    except (TypeError, ValueError):
        return None
    return value if 0 <= value < float('inf') else None


class Unavailable(RuntimeError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__('shared GitHub evidence unavailable: ' + reason)


class State:
    def __init__(self, repository, *, url=None, token=None):
        self.repository = repository
        self.url = (url or os.environ.get('TAUCETI_GITHUB_STATE_URL', DEFAULT_URL)).rstrip('/')
        parsed = urllib.parse.urlsplit(self.url)
        if (parsed.scheme != 'https' and not (parsed.scheme == 'http' and parsed.hostname in {'localhost', '127.0.0.1'})
                or parsed.username or parsed.password or parsed.query or parsed.fragment):
            raise ValueError('Invalid shared-state URL')
        self.token = token if token is not None else os.environ.get('TAUCETI_GITHUB_STATE_TOKEN', '')
        if not self.token and os.environ.get('TAUCETI_GITHUB_STATE_TOKEN_FILE'):
            self.token = Path(os.environ['TAUCETI_GITHUB_STATE_TOKEN_FILE']).expanduser().read_text().strip()
        self.lock = threading.Lock()
        self.stats = {'requests': 0, 'complete': 0, 'unavailable': 0}
        self.transport_hold = 0
        self.repair_demands = set()
        self.lost_demands = set()
        self.demand_failures = 0  # Repair requests lost in a row.
        self.repair_budget = REPAIR_BUDGET

    def _get(self, endpoint, *, _observe_only=False, _reply=True, **params):
        """One request. ``transport_hold`` always means it was not sent; without ``_reply`` a
        success status is all the caller needs, and the body is neither read nor judged."""
        with self.lock:
            if self.transport_hold > time.monotonic():
                raise Unavailable('transport_hold')
        headers = {'User-Agent': 'TauCetiTools/shared-evidence', 'Accept': 'application/json',
                   'Cache-Control': 'no-cache'}
        request_id = uuid.uuid4().hex
        headers['X-Request-ID'] = request_id
        if _observe_only:
            headers['X-TauCeti-Observe-Only'] = 'true'
        if self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        request = urllib.request.Request(self.url + '/v1/' + endpoint + '?' + urllib.parse.urlencode(
            dict(repository=self.repository, request_id=request_id, **params)), headers=headers)
        with self.lock:
            self.stats['requests'] += 1
            operation = params.get('operation', endpoint)
            operations = self.stats.setdefault('operations', {})
            operations[operation] = operations.get(operation, 0) + 1
        for attempt in range(len(RETRY_DELAYS) + 1):
            try:
                with urllib.request.urlopen(request, timeout=60) as response:
                    if not _reply:
                        return None
                    body = response.read(MAX_BYTES + 1)
                    checked_header = getattr(response, 'headers', {}).get('X-TauCeti-Checked-Revision')
                if len(body) > MAX_BYTES:
                    raise Unavailable('response_too_large')
                value = json.loads(body)
                break
            except urllib.error.HTTPError as error:
                # Only the status and Retry-After are kept; the body and URL are not logged.
                retry_after = _retry_after(error)
                error.close()
                if (error.code in RETRY_STATUSES and attempt < len(RETRY_DELAYS)
                        and (retry_after is None or retry_after <= MAX_RETRY_AFTER)):
                    with self.lock:
                        self.stats['retries'] = self.stats.get('retries', 0) + 1
                        held = self.transport_hold > time.monotonic()
                    if held:
                        raise Unavailable(f'transport_HTTP{error.code}') from None
                    delay = RETRY_DELAYS[attempt] if retry_after is None else max(retry_after, RETRY_DELAYS[attempt])
                    time.sleep(delay * random.uniform(0.8, 1.2))
                    continue
                hold = min(max(TRANSPORT_HOLD, retry_after or 0), MAX_TRANSPORT_HOLD)
                with self.lock:
                    self.transport_hold = max(self.transport_hold, time.monotonic() + hold)
                raise Unavailable(f'transport_HTTP{error.code}') from None
            except (OSError, ValueError, http.client.HTTPException) as error:
                # Transport diagnostics may contain URLs or credentials; retain only the class.
                with self.lock:
                    self.transport_hold = max(self.transport_hold, time.monotonic() + TRANSPORT_HOLD)
                raise Unavailable('transport_' + type(error).__name__) from None
        if not isinstance(value, dict):
            raise Unavailable('invalid_response')
        if checked_header is not None:
            if not checked_header.isdigit():
                raise Unavailable('invalid_checked_revision')
            value['checked_revision'] = int(checked_header)
        return value

    def query(self, operation, **args):
        pages, cursor, seen, revision, total_bytes, checked = [], None, set(), None, 0, None
        while True:
            params = dict(operation=operation, args=json.dumps(args, sort_keys=True))
            if cursor:
                params['cursor'] = cursor
            value = self._get('query', _observe_only=True, **params)
            if (value.get('version') == 1 and value.get('repository') == self.repository
                    and value.get('operation') == operation and value.get('status') == 'unavailable'
                    and value.get('complete') is False):
                self._demand(operation, args)
            if (value.get('version') != 1 or value.get('repository') != self.repository
                    or value.get('operation') != operation or value.get('status') != 'ok'
                    or value.get('complete') is not True or value.get('coverage') != 'complete'
                    or type(value.get('revision')) is not int or 'data' not in value):
                with self.lock:
                    self.stats['unavailable'] += 1
                raise Unavailable('coverage_' + operation)
            if revision is not None and value['revision'] != revision:
                raise Unavailable('mixed_pagination_revision')
            revision = value['revision']
            if checked is None:
                checked = value.get('checked_revision', revision)
                if type(checked) is not int or checked < revision:
                    raise Unavailable('invalid_checked_revision')
            total_bytes += len(json.dumps(value['data']).encode())
            if total_bytes > 2*MAX_BYTES or len(pages) >= 1000:
                raise Unavailable('snapshot_too_large')
            pages.append(value['data'])
            cursor = value.get('cursor')
            if not cursor:
                break
            if not isinstance(cursor, str) or len(cursor) > 512 or cursor in seen or not isinstance(value['data'], list):
                raise Unavailable('invalid_cursor')
            seen.add(cursor)
        if len(pages) > 1:
            if not all(isinstance(page, list) for page in pages):
                raise Unavailable('invalid_pagination')
            value['data'] = [row for page in pages for row in page]
        with self.lock:
            self.stats['complete'] += 1
        value['checked_revision'] = checked
        return value

    @property
    def can_demand(self):
        """Whether a missing resource can still be requested; another worker may use up the rest."""
        return (bool(self.token) and len(self.repair_demands) < self.repair_budget
                and self.demand_failures < DEMAND_FAILURE_LIMIT)

    def _demand(self, operation, args):
        """Only cold resources request repair; bound and coalesce the whole batch."""
        if not self.token:
            return
        key = operation, json.dumps(args, sort_keys=True)
        with self.lock:
            if (key in self.repair_demands or len(self.repair_demands) >= self.repair_budget
                    or self.demand_failures >= DEMAND_FAILURE_LIMIT):
                return
            self.repair_demands.add(key)
            self.stats['repair_demands'] = len(self.repair_demands)
        try:
            # Demand is not verified coverage; keep the original work pending. Any success
            # status means the request arrived: it counts and is not repeated.
            self._get('query', _reply=False, operation=operation, args=key[1])
        except Unavailable as error:
            # The request failed in transport. It is forgotten and reported as the transport
            # failure it is, so the caller waits out the hold and asks again.
            with self.lock:
                # Refused by a hold that another worker's failure set: it was never sent, so
                # it costs nothing. Otherwise it may be sent again once; lost a second time
                # it stays counted, so that one request that can never be delivered cannot
                # keep a worker waiting on holds for the rest of the batch.
                sent = error.reason != 'transport_hold'
                again = sent and key in self.lost_demands
                if sent:
                    self.lost_demands.add(key)
                    self.demand_failures += 1
                if not again:
                    self.repair_demands.discard(key)
                    self.stats['repair_demands'] = len(self.repair_demands)
            if not again:
                raise
        else:
            with self.lock:
                self.demand_failures = 0

    def changes(self, after, *, through=None):
        """Finish one observed change boundary before exposing its watermark."""
        rows, boundary = [], through
        while True:
            value = self._get('changes', after=str(after))
            current, page = value.get('revision'), value.get('changes')
            if (type(current) is not int or not isinstance(page, list)
                    or value.get('reset') or current < after):
                raise Unavailable('change_log_gap')
            if boundary is None:
                boundary = current
            for row in page:
                revision = row.get('revision') if isinstance(row, dict) else None
                if type(revision) is not int or revision <= after:
                    raise Unavailable('invalid_change_order')
                after = revision
                if revision <= boundary:
                    rows.append(row)
            if after >= boundary:
                return boundary, rows
            if not page:
                # Revision gaps may be generated by non-resource changes. A complete
                # empty tail proves the boundary; a truncated page never does.
                if current >= boundary:
                    return boundary, rows
                raise Unavailable('change_log_incomplete')

