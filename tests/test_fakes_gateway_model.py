"""Drive every bounded stimulus. The observer derives expected data from the graph and the fixture."""

from __future__ import annotations

from collections import deque
import json
import os
import pickle
import random
from pathlib import Path

from fakes.gateway import Gateway, Policy

GRAPH = Path(__file__).resolve().parents[1] / 'specs/fakes-gateway/gateway.graph'
BOUND = 4
NAMES = ('', 'READY', 'USER_UPDATE', 'RESUMED')
LOGIN = dict(token='test', intents=0, properties=dict(os='x', browser='x', device='x'))
BOT = dict(id='1', username='user', discriminator='0', global_name=None, avatar=None, bot=True)
URL = 'ws://127.0.0.1/resume'


def inputs(gw, sid):
    c = gw.connections[-1] if gw.connections else None
    session = gw.sessions.get(sid)
    size = len(session.events) if session and session.alive else 0
    if 0 < size < BOUND:
        yield 6
    if not c or not c.open:
        yield 1
        return
    yield from (2, 3, 4, 5, 7, 8, 9, 10, 13)
    yield from ((11, 12) if c.session else (14,))
    for k in range(BOUND + 2):
        if c.session or size < BOUND or not session or k < session.min_seq or k not in session.delivered:
            yield 20 + k


class Observer:
    def clock(self):
        return self.now

    def __init__(self):
        self.now = 0
        self.gw = Gateway(self.clock, policy=Policy(lifetime=float('inf')))
        self.sid = 'unknown'
        self.logs: dict[str, list] = {}
        self.live = set()
        self.phase = 0
        self.toggle = False

    def drive(self, i):
        if i == 1:
            self.gw.connect(URL)
        c = self.gw.connections[-1]

        def send(op, d):
            c.receive(json.dumps(dict(op=op, d=d)))

        if i == 2:
            send(1, len(self.logs[self.sid]) if self.phase == 2 else None)
        elif i == 3:
            c.signal(1)
        elif i == 4:
            self.now += 61
            self.gw.tick()
        elif i == 5:
            self.now += 5
            send(2, LOGIN)
        elif i == 6:
            data = dict(BOT, username=f'event-{len(self.logs[self.sid])}')
            self.gw.dispatch('USER_UPDATE', data)
            for sid in self.live:
                self.record(sid, 2, data)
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
            send(6, dict(token='test', session_id=self.sid, seq=i - 20))
        output, c.out = c.out, []
        return c, output

    def record(self, sid, kind, data):
        log = self.logs[sid]
        log.append(dict(op=0, t=NAMES[kind], s=len(log) + 1, d=data))

    def step(self, state):
        phase, history, owed, i, codes, toggle, sent, low = state
        c, output = self.drive(i)
        if i == 5 and self.phase == 1:
            expected = str(len(self.logs) + 1)
            self.sid = output[0]['d']['session_id']
            assert self.sid == expected
            self.logs[expected] = []
            self.live.add(expected)
            self.record(
                expected,
                1,
                dict(
                    v=6,
                    user=BOT,
                    guilds=[],
                    session_id=expected,
                    resume_gateway_url=URL,
                    application=dict(id='1', flags=0, flags_new='0'),
                ),
            )
        if i >= 20 and phase == 2:
            self.record(self.sid, 3, {})
        if not history:
            self.live.discard(self.sid)

        expected_output = []
        for code in codes:
            if code >= 1000:
                expected_output.append(code)
            elif code >= 100:
                kind, j = divmod(code, 100)
                event = self.logs[self.sid][j - 1]
                assert event['t'] == NAMES[kind]
                expected_output.append(event)
            else:
                data = {10: dict(heartbeat_interval=41250), 9: True, -9: False}.get(code)
                expected_output.append(dict(op=abs(code), d=data, t=None, s=None))
        assert output == expected_output
        reason = {4: 'heartbeat timeout', 13: 'opcode', 14: 'unauthenticated'}.get(i)
        if i == 5 or i >= 20:
            if self.phase == 2:
                reason = 'duplicate login'
            elif i >= 20 and history and not 1 <= i - 20 <= sent and codes == [-9]:
                reason = 'resume sequence'
        self.gw.check(*([reason] if reason else []))
        self.toggle = not self.toggle
        assert toggle == self.toggle and c.owed == owed
        self.phase = phase
        assert phase == (0 if not c.open else 2 if c.session else 1)
        assert self.logs.keys() == self.gw.sessions.keys()
        for sid, log in self.logs.items():
            session = self.gw.sessions[sid]
            assert session.id == sid and session.alive == (sid in self.live)
            assert session.events == log
            attached = phase == 2 and sid == self.sid
            assert session.connection is (c if attached else None)
            if attached:
                assert c.session is session and session.alive
        if history:
            current = self.gw.sessions[self.sid]
            assert current.min_seq == low
            possible = current.delivered | (c.sent if phase == 2 else set())
            assert possible == set(range(1, sent + 1))
        else:
            assert sent == 0 and low == 1
        assert history == ([NAMES.index(e['t']) for e in self.logs[self.sid]] if self.sid in self.live else [])


def test_all_transitions():
    rows = [json.loads(line) for line in GRAPH.read_text().splitlines()]
    assert rows[0][0] == [0, [], False, 0, [], False, 0, 1]
    links = [{rows[t][0][3]: t for t in edges} for _, edges in rows]
    assert all(len(link) == len(edges) for link, (_, edges) in zip(links, rows))
    paths: dict[int, tuple] = {0: ()}
    queue = deque([0])
    while queue:
        source = queue.popleft()
        for target in links[source].values():
            if target not in paths:
                paths[target] = paths[source] + (target,)
                queue.append(target)
    assert len(paths) == len(rows)
    assert set().union(*links) == set(range(1, 15)) | set(range(20, 22 + BOUND))

    # Clone only in-process snapshots from the checked breadth-first traversal.
    for alternate in (False, True):
        obs = Observer()
        cursor = 0
        if alternate:
            for i in (1, 5, 2, 2, 3, 2, 7, 1, 2, 8):
                cursor = links[cursor][i]
                obs.step(rows[cursor][0])
        snapshots = {0: pickle.dumps(obs)}
        for source, path in paths.items():
            prefix = snapshots.pop(source)
            for target in links[source].values():
                peer = pickle.loads(prefix)
                assert peer.gw.now.__self__ is peer
                if path or not alternate:
                    assert set(inputs(peer.gw, peer.sid)) == links[source].keys()
                peer.step(rows[target][0])
                if paths[target] == path + (target,):
                    snapshots[target] = pickle.dumps(peer)
        assert not snapshots


def test_walks():
    rows = [json.loads(line) for line in GRAPH.read_text().splitlines()]
    seen = set()
    for seed in range(500 if os.getenv('GATEWAY_LONG') == '1' else 50):
        rng = random.Random(seed)
        peer = Observer()
        cursor = 0
        for _ in range(80):
            edges = rows[cursor][1]
            assert set(inputs(peer.gw, peer.sid)) == {rows[t][0][3] for t in edges}
            cursor = rng.choice(edges)
            seen.add(rows[cursor][0][3])
            peer.step(rows[cursor][0])
    assert seen == set(range(1, 15)) | set(range(20, 22 + BOUND))


def test_repeated():
    rows = [json.loads(line) for line in GRAPH.read_text().splitlines()]
    for beats in range(1, 6):
        observer = Observer()
        current = 0
        for i in (1, 5) + (2,) * beats + (3, 6, 8, 1, 21, 3, 2, 6):
            current = next(t for t in rows[current][1] if rows[t][0][3] == i)
            observer.step(rows[current][0])
