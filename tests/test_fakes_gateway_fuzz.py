"""Set GATEWAY_LONG=1 for the extended Hypothesis run."""

import json
import math
import os
import time

from hypothesis import given, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, rule, invariant

from fakes import payloads as p
from fakes.gateway import Gateway

LONG = os.getenv('GATEWAY_LONG') == '1'
FAST = settings(max_examples=1000 if LONG else 50, derandomize=True, deadline=None)
HEAVY = settings(max_examples=100 if LONG else 8, derandomize=True, deadline=None)
LOGIN = dict(token='test', intents=0, properties=dict(os='x', browser='y', device='z'))


def send(c, op, d):
    c.receive(json.dumps(dict(op=op, d=d)))


@FAST
@given(
    st.one_of(
        st.binary(),
        st.text(),
        st.recursive(
            st.one_of(st.none(), st.integers(), st.text(), st.booleans()),
            lambda x: st.one_of(st.lists(x, max_size=5), st.dictionaries(st.text(), x, max_size=4)),
            max_leaves=15,
        ),
    ),
    st.sampled_from([1, 2, 3, 4, 6, 8, 31, 43, 0, 9, 17]),
    st.booleans(),
)
def test_malformed(raw, op, auth):
    gw = Gateway(lambda: 0, [p.guild(1)])
    c = gw.connect()
    if auth:
        send(c, 2, LOGIN)
    if isinstance(raw, (bytes, str)):
        c.receive(raw)
    else:
        send(c, op, raw)
    if not c.open:
        assert c.out[-1] in (4001, 4002, 4003, 4004, 4005, 4013) and gw.violations
    else:
        assert c.received[-1]['op'] in (1, 2, 3, 4, 6, 8, 31, 43)


@FAST
@given(st.integers(1, 1000000), st.floats(0, 100000000, allow_nan=False, allow_infinity=False), st.integers(-1, 1))
def test_clock_edges(ms, start, direction):
    t = start
    gw = Gateway(lambda: t, interval=ms)
    c = gw.connect()
    t = start + max(ms * 60 / 41250, ms / 1000 + 1)
    if direction:
        t = math.nextafter(t, math.inf if direction > 0 else 0)
    gw.tick()
    assert c.open == (direction <= 0)


@FAST
@given(st.floats(0, 4.999, allow_nan=False, allow_infinity=False), st.integers(1, 10000))
def test_reset_rounding(delay, offset):
    t = time.monotonic() + offset
    gw = Gateway(lambda: t)
    send(gw.connect(), 2, LOGIN)
    t += delay
    assert abs(gw.limit()['reset_after'] - (86400 - delay) * 1000) <= 0.501
    send(gw.connect(), 2, LOGIN)
    gw.check('identify rate')


@HEAVY
@given(st.integers(2, 40), st.lists(st.integers(1, 2**64 - 1), min_size=1, max_size=30, unique=True))
def test_many_shards(count, ids):
    gw = Gateway(lambda: 0, [p.guild(i) for i in ids], max_concurrency=count)
    clients = [gw.connect() for _ in range(count)]
    for i, c in enumerate(clients):
        send(c, 2, dict(LOGIN, shard=[i, count], intents=1))
    for i, c in enumerate(clients):
        expected = [str(gid) for gid in ids if gid // 4194304 % count == i]
        assert [e['d']['id'] for e in c.out[2:]] == expected
        assert [g['id'] for g in c.out[1]['d']['guilds']] == expected
    gw.check()


@HEAVY
@given(st.integers(0, 4200), st.text(max_size=40))
def test_chunks(size, nonce):
    # Distinct IDs with a common member template keep the input cheap.
    g = p.guild(1)
    m = p.member(1)
    g['members'] = [dict(m, user=dict(m['user'], id=str(i + 1))) for i in range(size)]
    g['member_count'] = size
    gw = Gateway(lambda: 0, [g], privileged=2)
    c = gw.connect()
    send(c, 2, dict(LOGIN, intents=2))
    send(c, 8, dict(guild_id=1, query='', limit=0, nonce=nonce))
    chunks = [e['d'] for e in c.out[2:]]
    assert len(chunks) == max(1, math.ceil(size / 1000))
    assert [m for chunk in chunks for m in chunk['members']] == g['members']
    for i, chunk in enumerate(chunks):
        assert len(chunk['members']) <= 1000
        assert chunk['chunk_count'] == len(chunks) and chunk['chunk_index'] == i
        assert chunk.get('nonce') == (nonce if len(nonce.encode()) <= 32 else None)
    gw.check()


class Replay(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        self.gw = Gateway(lambda: 0)
        self.c = self.gw.connect()
        send(self.c, 2, LOGIN)
        self.history = [self.c.out[-1]]
        self.minimum = 1

    @rule(uid=st.integers(1, 2**63))
    def event(self, uid):
        data = p.user(uid)
        self.gw.dispatch('USER_UPDATE', data)
        self.history.append(dict(op=0, t='USER_UPDATE', s=len(self.history) + 1, d=data))

    @rule(lag=st.integers(0, 100), missed=st.integers(0, 8))
    def reconnect(self, lag, missed):
        seq = max(1, len(self.history) - lag)
        self.c.close(1006)
        for i in range(missed):
            self.event(i + 1)
        self.c = self.gw.connect(self.gw.resume_url)
        send(self.c, 6, dict(token='test', session_id='1', seq=seq))
        self.c.out.pop(0)  # HELLO
        if seq < self.minimum:
            assert self.c.out == [dict(op=9, d=False, t=None, s=None)]
            self.c.out.clear()
            seq = self.minimum
            send(self.c, 6, dict(token='test', session_id='1', seq=seq))
        self.history.append(dict(op=0, t='RESUMED', s=len(self.history) + 1, d={}))
        assert self.c.out == self.history[seq:]
        self.minimum = len(self.history)

    @rule()
    def beat(self):
        self.c.signal(1)
        send(self.c, 1, len(self.history))
        assert self.c.out[-1]['op'] == 11
        self.minimum = len(self.history)

    @invariant()
    def same_log(self):
        assert self.gw.sessions['1'].events == self.history
        self.gw.check()


TestReplay = Replay.TestCase
TestReplay.settings = settings(
    max_examples=200 if LONG else 12, stateful_step_count=50 if LONG else 15, deadline=None, derandomize=True
)
