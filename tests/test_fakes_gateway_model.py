"""Exercise every edge of Gateway.tla, including inputs a well-behaved client would avoid."""

from __future__ import annotations

from collections import deque
import json
from pathlib import Path

from fakes.gateway import Gateway
from fakes.payloads import user

GRAPH = Path(__file__).resolve().parents[1] / 'specs/fakes-gateway/gateway.graph'
BOUND = 4
NAMES = ('', 'READY', 'USER_UPDATE', 'RESUMED')
LOGIN = dict(token='test', intents=0, properties=dict(os='x', browser='x', device='x'))


def inputs(gw):
    # Enumerate stimuli from the concrete peer and bounds independently of the DOT edges.
    c = gw.connections[-1] if gw.connections else None
    s = gw.sessions.get(str(len(gw.sessions)))
    size = len(s.events) if s and s.alive else 0
    if 0 < size < BOUND:
        yield 6
    if not c or not c.open:
        yield 1
        return
    yield from (2, 3, 4, 5, 7, 8, 9, 10, 13)
    yield from ((11, 12) if c.session else (14,))
    for k in range(BOUND + 2):
        if c.session or size < BOUND or not 1 <= k <= size:
            yield 20 + k


def step(gw, i, clock):
    if i == 1:
        gw.connect(gw.resume_url)
    c = gw.connections[-1]

    def send(op, data):
        c.receive(json.dumps(dict(op=op, d=data)))

    if i == 2:
        send(1, len(c.session.events) if c.session else None)
    elif i == 3:
        c.signal(1)
    elif i == 4:
        clock[0] = c.deadline + 1
        gw.tick()
    elif i == 5:
        clock[0] += 5
        send(2, LOGIN)
    elif i == 6:
        gw.dispatch('USER_UPDATE', user(1))
    elif i in (7, 8):
        c.close(1000 if i == 7 else 4000, client=True)
    elif i == 9:
        c.close(4009)
    elif i == 10:
        c.signal(7)
    elif i in (11, 12):
        c.signal(9, i == 11)
    elif i in (13, 14):
        send(99 if i == 13 else 3, {})
    elif i >= 20:
        send(6, dict(token='test', session_id=str(len(gw.sessions)), seq=i - 20))
    output, c.out = c.out, []
    return output


def abstract(gw, i, output):
    c = gw.connections[-1]
    phase = 0 if not c.open else 2 if c.session else 1
    s = gw.sessions.get(str(len(gw.sessions)))
    log = s.events if s and s.alive else []
    if phase == 2:
        assert s and s.alive and s.connection is c and s is c.session
    elif s:
        assert s.connection is None
    assert [m['s'] for m in log] == list(range(1, len(log) + 1))
    codes = []
    for m in output:
        if type(m) is int:
            codes.append(m)
        elif m['op'] == 0:
            assert m == log[m['s'] - 1]
            if m['t'] == 'USER_UPDATE':
                assert m['d'] == user(1)
            elif m['t'] == 'RESUMED':
                assert m['d'] == {}
            codes.append(100 * NAMES.index(m['t']) + m['s'])
        else:
            assert m['s'] is None and m['t'] is None
            if m['op'] == 9:
                assert type(m['d']) is bool
                codes.append(9 if m['d'] else -9)
            else:
                assert m['d'] == ({'heartbeat_interval': 45000} if m['op'] == 10 else None)
                codes.append(m['op'])
    return [phase, [NAMES.index(m['t']) for m in log], c.owed, i, codes]


def test_all_transitions():
    rows = [json.loads(line) for line in GRAPH.read_text().splitlines()]
    initial = 0
    assert rows[initial][0] == [0, [], False, 0, []]
    paths: dict[int, tuple] = {initial: ()}
    queue = deque([initial])
    actions = set()
    while queue:
        source = queue.popleft()
        state, links = rows[source]
        choices = {rows[target][0][3]: target for target in links}
        assert len(choices) == len(links)
        actions.update(choices)
        for action, target in choices.items():
            clock = [0.0]
            gw = Gateway(lambda: clock[0])
            for prior in paths[source]:
                result = step(gw, prior, clock)
            if paths[source]:
                assert abstract(gw, state[3], result) == state
            assert set(inputs(gw)) == choices.keys()
            output = step(gw, action, clock)
            assert abstract(gw, action, output) == rows[target][0], (source, action, target)
            if target not in paths:
                paths[target] = paths[source] + (action,)
                queue.append(target)
    assert len(paths) == len(rows)
    assert actions == set(range(1, 15)) | set(range(20, 22 + BOUND))
