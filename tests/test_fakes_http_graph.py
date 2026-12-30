"""Compare the whole labelled transition system, including rejected requests and self-loops."""

import json
from collections import deque
from copy import deepcopy
from pathlib import Path

from fakes import payloads
from fakes.http import AGENT, JSON, Bucket, Fault, Limits, Rest

START = 1700000000
IP = '127.0.0.1'
HEADERS = {'User-Agent': AGENT}
GRAPH = Path(__file__).resolve().parents[1] / 'specs' / 'fakes-http' / 'graph.json'
PATHS = {
    2: '/channels/1/a',
    3: '/channels/1/b',
    4: '/channels/2/a',
    5: '/interactions/1/x/callback',
    6: '/users/@me',
    7: '/denied',
}


class Endpoints:
    def handle(self, method, path, query, body, now):
        if path == '/denied':
            return 403, {}, {'code': 50013, 'message': 'Forbidden'}
        return 200, {}, {}


def initial(quota):
    rest = Rest(limits=Limits(global_limit=3, invalid_limit=2, invalid_seconds=2) if quota else Limits())
    if quota:
        rest.limits.bind(Bucket('h', 2, 2), ('GET', '/channels/1/[ab]'))
        rest.limits.bind(Bucket('h', 2, 2, (1, 2)), ('GET', '/channels/2/a'))
        rest.mount(Endpoints(), *(('GET', path) for op, path in PATHS.items() if op != 6))
    else:
        rest.webhook()
    return rest, START, None


def snapshot(rest, at, target):
    if not rest.mounts:
        value = rest.messages.get(target)
        return [int('1' in rest.hooks), {'sent': 1, 'edited': 2}[value['content']] if value else 0]

    def window(key):
        count, end = rest.limits.windows.get(key, (0, 0))
        return (count, int(end - at)) if end > at else (0, 0)

    user = ('ip', IP)
    a, b = [window((user, ('h', ('channels', channel)))) for channel in ('1', '2')]
    shared = window(('shared', ('h', ('channels', '2'))))
    assert shared == (min(b[0], 1), b[1])
    invalid = rest.limits.invalid[IP]
    return [window(('global', user))[0], *a, *b, invalid.count(at), invalid.count(at - 1)]


def quota_step(rest, at, op):
    if op == 1:
        return (rest, at + 1, None), []
    status, h, body = rest.handle('GET', PATHS[op], {}, None, lambda: at, headers=HEADERS)
    if h.get('Content-Type') == 'text/html':
        assert status == 429 and body.startswith(b'<html>') and len(h) == 1
        return (rest, at, None), [429, 4, -1, 0, 0]
    scope = h.pop('X-RateLimit-Scope', None)
    result = [status, [None, 'user', 'shared', 'global'].index(scope), -1, 0, 0]
    if op in (2, 3, 4) and scope != 'global':
        assert h.pop('X-RateLimit-Bucket') == 'h'
        assert h.pop('X-RateLimit-Limit') == '2'
        result[2] = int(h.pop('X-RateLimit-Remaining'))
        result[3] = float(h.pop('X-RateLimit-Reset-After'))
        assert float(h.pop('X-RateLimit-Reset')) == at + result[3]
    if scope:
        result[4] = int(h.pop('Retry-After'))
        assert body == {
            'global': scope == 'global',
            'retry_after': float(result[4]),
            'message': 'The resource is being rate limited.' if scope == 'shared' else 'You are being rate limited.',
        }
        assert type(body['retry_after']) is float
        if scope == 'global':
            assert h.pop('X-RateLimit-Global') == 'true'
    else:
        assert (
            body
            == {200: {}, 401: {'message': 'Unauthorized', 'code': 40001}, 403: {'message': 'Forbidden', 'code': 50013}}[
                status
            ]
        )
    assert dict(h) == {'Content-Type': JSON, 'Via': '1.1 google'}
    return (rest, at, None), result


def hook_step(rest, at, target, op):
    method = {10: 'GET', 11: 'PATCH', 12: 'DELETE', 13: 'GET', 14: 'DELETE'}.get(op, 'POST')
    path = '/webhooks/1/' + ('bad' if op == 13 else 'hook')
    if op in (10, 11, 12):
        path += '/messages/' + (target or '0')
    if op in (16, 17):
        rest.plans.append(Fault(502, after=op == 17))
    before = len(rest.messages)
    data = {} if op == 15 else {'content': 'edited' if op == 11 else 'sent'}
    status, h, body = rest.handle(method, path, {'wait': '0' if op == 9 else '1'}, data, lambda: at, headers=HEADERS)
    if len(rest.messages) > before:
        assert op in (8, 9, 17)
        target = next(reversed(rest.messages))
    assert len(rest.messages) == before + int(op in (8, 9, 17) and '1' in rest.hooks) - int(status == 204 and op == 12)
    expected_headers = {} if status == 502 else {'Via': '1.1 google'}
    if status != 204:
        expected_headers['Content-Type'] = JSON
    assert dict(h) == expected_headers
    if status == 200:
        payloads.validate('message', body)
        assert body == rest.messages[target] and body['webhook_id'] == '1'
        value = {'sent': 1, 'edited': 2}[body['content']]
    elif status == 204:
        assert body is None
        value = 0
    else:
        assert type(body['message']) is str
        value = body['code']
    # The webhook projection factors out independent quota clocks.
    return (rest, at + 1, target), [status, value]


def test_every_rest_transition():
    graph = json.loads(GRAPH.read_bytes())
    reached = {i: initial(len(s) == 7) for i, (s, op, _, _) in enumerate(graph) if op == 0}
    assert len(reached) == 2
    queue = deque(reached)
    actions = set()
    while queue:
        source = queue.popleft()
        state, _, _, edges = graph[source]
        rest, at, target = reached[source]
        assert snapshot(rest, at, target) == state
        # Enumerate the fake's input alphabet independently of TLC.
        expected = range(1, 8) if rest.mounts else range(8, 18)
        assert [graph[i][1] for i in edges] == list(expected)
        for op, index in zip(expected, edges):
            actions.add(op)
            clone = deepcopy(rest, {id(rest._lock): rest._lock})
            if rest.mounts:
                after, output = quota_step(clone, at, op)
            else:
                after, output = hook_step(clone, at, target, op)
            assert [snapshot(*after), op, output] == graph[index][:3], (state, op, graph[index][:3])
            if index not in reached:
                clone.requests.clear()
                reached[index] = after
                queue.append(index)
    assert len(reached) == len(graph)
    assert actions == set(range(1, 18))
