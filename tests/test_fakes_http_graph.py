"""Compare the whole labelled transition system, including rejected requests and self-loops."""

import json
from collections import deque
from datetime import datetime, timezone
from decimal import Decimal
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
    def handle(self, method, path, query, body, now, files=None):
        if path == '/denied':
            return 403, {}, {'code': 50013, 'message': 'Forbidden'}
        return 200, {}, {}


def initial(quota, history) -> tuple:
    rest = Rest(limits=Limits(global_limit=3, invalid_limit=2, invalid_seconds=2) if quota else Limits())
    if quota:
        rest.limits.bind(Bucket('h', 2, 2, fixed=True), ('GET', '/channels/1/[ab]'))
        rest.limits.bind(Bucket('h', 2, 2, (1, 2), fixed=True), ('GET', '/channels/2/a'))
        rest.mount(Endpoints(), *(('GET', path) for op, path in PATHS.items() if op != 6))
    else:
        rest.webhook()
    # Independent prefixes leave the same abstract state. The two older
    # histories include an expired invalid entry or an unaddressable message.
    for i in range(history):
        if quota:
            rest.handle('GET', PATHS[6 if i == 0 else 2], {}, None, lambda: START - 6 + i)
        else:
            rest.handle('POST', '/webhooks/1/hook', {}, {'content': 'older'}, lambda: START - 6 + i)
    return rest, START, None, None


def snapshot(rest, at, target, expected):
    if not rest.mounts:
        value = rest.messages.get(target)
        assert value == expected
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


def compare(actual, status, headers, body):
    code, received, data = actual
    assert code == status and sorted(received.items()) == sorted(headers.items())
    if isinstance(body, bytes):
        assert data == body
    else:
        # Python considers True and 1 equal. JSON distinguishes these wire types.
        assert json.dumps(data, sort_keys=True) == json.dumps(body, sort_keys=True)


def quota_step(rest, at, op, output, state):
    if op == 1:
        assert output == []
        return rest, at + 1, None, None
    actual = rest.handle('GET', PATHS[op], {}, None, lambda: at, headers=HEADERS)
    status, scope, remaining, reset, retry = output
    assert list(rest.limits.invalid[IP]) == [at - 1] * state[6] + [at] * state[5]
    if scope == 4:
        compare(actual, 429, {'Content-Type': 'text/html'}, b'<html>Too many requests</html>')
        assert output == [429, 4, -1, 0, 0]
        return rest, at, None, None
    headers = {'Via': '1.1 google', 'Content-Type': JSON}
    if op in (2, 3, 4) and scope != 3:
        headers.update(
            {
                'X-RateLimit-Bucket': 'h',
                'X-RateLimit-Limit': '2',
                'X-RateLimit-Remaining': str(remaining),
                'X-RateLimit-Reset': f'{at + reset}.000',
                'X-RateLimit-Reset-After': f'{reset}.000',
            }
        )
    else:
        assert remaining == -1 and reset == 0
    if scope:
        headers['X-RateLimit-Scope'] = {1: 'user', 2: 'shared', 3: 'global'}[scope]
        headers['Retry-After'] = str(retry)
        if scope == 3:
            headers['X-RateLimit-Global'] = 'true'
        body = {
            'global': scope == 3,
            'retry_after': float(retry),
            'message': 'The resource is being rate limited.' if scope == 2 else 'You are being rate limited.',
        }
    else:
        assert retry == 0
        body = {200: {}, 401: {'message': 'Unauthorized', 'code': 40001}, 403: {'message': 'Forbidden', 'code': 50013}}[
            status
        ]
    compare(actual, status, headers, body)
    return rest, at, None, None


def timestamp(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


def sent(at) -> dict:
    return dict(
        id=str(((at - 1420070400) * 1000) << 22),
        channel_id='2',
        webhook_id='1',
        author=dict(
            id='1',
            username='hook',
            discriminator='0',
            global_name=None,
            avatar=None,
            bot=True,
            flags=0,
            public_flags=0,
            primary_guild=None,
        ),
        content='sent',
        timestamp=timestamp(at),
        edited_timestamp=None,
        tts=False,
        mention_everyone=False,
        mentions=[],
        mention_roles=[],
        attachments=[],
        embeds=[],
        pinned=False,
        type=0,
        components=[],
        flags=0,
    )


def hook_step(rest, at, target, expected, op, output, live):
    method = {10: 'GET', 11: 'PATCH', 12: 'DELETE', 13: 'GET', 14: 'DELETE'}.get(op, 'POST')
    path = '/webhooks/1/' + ('bad' if op == 13 else 'hook')
    if op in (10, 11, 12):
        path += '/messages/' + (target or '0')
    if op in (16, 17):
        rest.plans.append(Fault(502, after=op == 17))
    status, value = output
    before = deepcopy(rest.messages)
    if op in (8, 9, 17) and live:
        expected = sent(at)
        target = expected['id']
        before[target] = expected
    elif op == 11 and status == 200:
        expected = dict(expected, content='edited', edited_timestamp=timestamp(at))
        before[target] = expected
    elif op == 12 and status == 204:
        del before[target]
        expected = None
    data = {} if op == 15 else {'content': 'edited' if op == 11 else 'sent'}
    actual = rest.handle(method, path, {'wait': '0' if op == 9 else '1'}, data, lambda: at, headers=HEADERS)
    assert rest.messages == before
    headers = {} if status == 502 else {'Via': '1.1 google'}
    if status != 204:
        headers['Content-Type'] = JSON
    if status == 200:
        assert expected is not None and value == {'sent': 1, 'edited': 2}[expected['content']]
        payloads.validate('message', actual[2])
        body = expected
    elif status == 204:
        assert value == 0
        body = None
    else:
        errors = {
            0: 'Server error',
            10015: 'Unknown Webhook',
            10008: 'Unknown Message',
            50027: 'Invalid webhook token',
            50006: 'Cannot send an empty message',
        }
        body = {'message': errors[value], 'code': value}
    compare(actual, status, headers, body)
    return rest, at + 1, target, expected


def step_initial(history):
    rest = Rest(limits=Limits())
    rest.limits.bind(Bucket('steps', 5, 0.4), ('GET', '/steps'))
    rest.mount(Endpoints(), ('GET', '/steps'))
    for i in range(history):
        rest.handle('GET', '/steps', {}, None, lambda: START - 6 + i)
    return rest, Decimal(START), None, None


def step_snapshot(rest, at, target, expected):
    full = rest.limits.full.get((('ip', IP), ('steps', ())), at)
    return [max(0, (full - at) * 10)]


def step_request(rest, at, op, output):
    if op == 18:
        assert not output
        return rest, at + Decimal('0.1'), None, None
    status, remaining, reset, header, retry = output
    headers = {
        'Via': '1.1 google',
        'Content-Type': JSON,
        'X-RateLimit-Bucket': 'steps',
        'X-RateLimit-Limit': '5',
        'X-RateLimit-Remaining': str(remaining),
        'X-RateLimit-Reset': f'{at + Decimal(reset) / 10:.3f}',
        'X-RateLimit-Reset-After': f'{reset / 10:.3f}',
    }
    body = {}
    if status == 429:
        headers['Retry-After'] = str(header)
        headers['X-RateLimit-Scope'] = 'user'
        body = {'global': False, 'retry_after': retry / 10, 'message': 'You are being rate limited.'}
    else:
        assert header == retry == 0
    compare(rest.handle('GET', '/steps', {}, None, lambda: at), status, headers, body)
    return rest, at, None, None


def test_every_rest_transition():
    graph = json.loads(GRAPH.read_bytes())
    for history in (0, 1, 3):
        replay(graph, history)


def replay(graph, history):
    reached = {
        i: step_initial(history) if len(s) == 1 else initial(len(s) == 7, history)
        for i, (s, op, _, _) in enumerate(graph)
        if op == 0
    }
    assert len(reached) == 3
    queue = deque(reached)
    actions = set()
    while queue:
        source = queue.popleft()
        state, _, _, edges = graph[source]
        rest, at, target, message = reached[source]
        observe = step_snapshot if len(state) == 1 else snapshot
        assert observe(*reached[source]) == state
        expected = {1: range(18, 20), 7: range(1, 8), 2: range(8, 18)}[len(state)]
        assert [graph[i][1] for i in edges] == list(expected)
        for op, index in zip(expected, edges):
            actions.add(op)
            clone = deepcopy(rest, {id(rest._lock): rest._lock})
            successor, _, output, _ = graph[index]
            if len(state) == 1:
                after = step_request(clone, at, op, output)
            elif rest.mounts:
                after = quota_step(clone, at, op, output, successor)
            else:
                after = hook_step(clone, at, target, message, op, output, state[0])
            assert observe(*after) == successor, (state, op, graph[index][:3])
            if index not in reached:
                reached[index] = after
                queue.append(index)
    assert len(reached) == len(graph)
    assert actions == set(range(1, 20))


def quota_history(operations):
    """Reference log of admitted traffic. A tick expires old entries."""
    rest, at, _, _ = initial(True, 0)
    spent = 0
    errors = []
    channels = {1: [], 2: []}
    for op in operations:
        if op == 1:
            spent = 0
            errors = [t for t in errors if t == at]
            for uses in channels.values():
                if uses and uses[0] < at:
                    uses.clear()
            output = []
        elif len(errors) == 2:
            output = [429, 4, -1, 0, 0]
        elif op == 5:
            output = [200, 0, -1, 0, 0]
        elif spent == 3:
            errors.append(at)
            output = [429, 3, -1, 0, 1]
        else:
            spent += 1
            if op in (6, 7):
                errors.append(at)
                output = [401 if op == 6 else 403, 0, -1, 0, 0]
            else:
                uses = channels[2 if op == 4 else 1]
                if len(uses) == 2:
                    scope = 1
                    errors.append(at)
                else:
                    scope = 2 if op == 4 and uses else 0
                    uses.append(at)
                remaining = uses[0] + 2 - at
                output = [429 if scope else 200, scope, 2 - len(uses), remaining, remaining if scope else 0]
        now = at + (op == 1)
        state = [spent]
        for uses in channels.values():
            state.extend((len(uses), uses[0] + 2 - now if uses else 0))
        state.extend((errors.count(now), errors.count(now - 1)))
        if output and output[0] in (401, 403):
            rest.expect(output[0])
        after = quota_step(rest, at, op, output, state)
        assert snapshot(*after) == state
        at = now
    rest.assert_clean()


def webhook_history(operations):
    """Keep all issued IDs, including deleted messages and unconfirmed writes."""
    rest, at, _, _ = initial(False, 0)
    issued = []
    messages = {}
    live = True
    for op, index in operations:
        target = issued[index % len(issued)] if issued else '0'
        old = messages.get(target)
        if op in (16, 17):
            output = (502, 0)
            if op == 17 and not live:
                rest.expect(404)
        elif not live:
            output = (404, 10015)
        elif op in (10, 11, 12) and old is None:
            output = (404, 10008)
        elif op == 10:
            assert old is not None
            output = (200, 1 if old['content'] == 'sent' else 2)
        else:
            output = {
                8: (200, 1),
                9: (204, 0),
                11: (200, 2),
                12: (204, 0),
                13: (401, 50027),
                14: (204, 0),
                15: (400, 50006),
            }[op]
        if 400 <= output[0] < 500:
            rest.expect(output[0])
        hook_step(rest, at, target, old, op, output, live)
        if live and op in (8, 9, 17):
            msg = sent(at)
            issued.append(msg['id'])
            messages[msg['id']] = msg
        elif output == (200, 2) and op == 11:
            assert old is not None
            messages[target] = dict(old, content='edited', edited_timestamp=timestamp(at))
        elif op == 12 and output[0] == 204:
            del messages[target]
        elif op == 14:
            live = False
        assert rest.messages == messages
        assert set(rest.hooks) == ({'1'} if live else set())
        at += 1
    rest.assert_clean()


def test_request_histories():
    quota_history([2, 3, 7, 4])
    quota_history([5, 5, 5, 2, 3, 2, 1, 4, 4, 4, 1, 6, 1, 1])
    webhook_history([(17, 0), (8, 0), (10, 1), (11, 1), (11, 1), (10, 1), (10, 0), (12, 1), (10, 1), (10, 0)])
    webhook_history([(16, 0), (9, 0), (13, 0), (15, 0), (14, 0), (17, 0), (8, 0)])
