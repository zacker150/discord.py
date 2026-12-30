"""Compare both sets of edges. Generate the client's choices independently of TLC."""

import json
import struct

import nacl.secret
from collections import deque
from copy import deepcopy
from pathlib import Path

from fakes.voice import Close, Frame, KEY, MODE, Placement, STATE, Transitions, VoiceRules


def connected():
    place = Placement()
    place.join(100)
    rules = VoiceRules(place, lambda: 0)
    rules.open()
    return rules


def auth(rules, op=0, **fields):
    place = rules.place
    data = dict(server_id=place.guild, session_id=place.session, token=place.token)
    if op == 0:
        data.update(user_id=place.user, max_dave_protocol_version=1)
    data.update(fields)
    return Frame(op, data)


def initial(area):
    if area == 'place':
        return Placement()
    if area in ('dave', 'group'):
        return Transitions(lambda: 0, 1, allow_legacy=True)
    rules = connected()
    if area == 'buffer':
        ready = rules.receive(auth(rules).wire())[0]
        assert isinstance(ready, Frame) and ready.op == 2
    return rules


def abstract(area, obj):
    if area == 'place':
        return int(obj.channel or 0)
    if area == 'group':
        assert obj.version == 1
        if obj.pending is not None:
            assert obj.pending == 4
            return {(0, 30): 1, (1, 29): 3, (1, 30): 7}[obj.epoch, obj.operation]
        if obj.readd:
            return {0: 4, 1: 6}[obj.epoch]
        return {0: 0, 1: 2, 2: 5}[obj.epoch]
    if area == 'dave':
        if obj.pending is not None:
            assert (obj.pending, obj.version, obj.preparing) == (5, 1, 0)
            return 1
        return {(1, 1): 0, (0, 0): 2, (0, 1): 3}[obj.version, obj.preparing]
    if area == 'buffer':
        buf = obj.buffer
        assert [f.seq for f in buf.history] == list(range(buf.floor + 1, buf.sent + 1))
        return 10 * buf.sent + buf.floor
    if obj.closed is not None:
        return 7
    if obj.generation is None:
        assert not obj.authenticated
        return 0
    phase = 3 if obj.speaking else 2 if obj.mode else 1
    return phase if obj.authenticated else phase + 3


ACKS = ['none', 'one', 'two', 'three']


def choices(area, obj):
    if area == 'place':
        return ['join', 'reverse', 'override', 'leave', 'full']
    if area == 'buffer':
        buf = obj.buffer
        return ACKS[: buf.sent + 1] + (['emit'] if buf.sent < 3 else []) + (['evict'] if buf.history else [])
    if area == 'group':
        return ['accept', 'invalid', 'stale'] + {
            0: ['welcome'],
            2: ['commit'],
            4: ['welcome'],
            5: ['sole'],
            6: ['welcome'],
        }.get(abstract(area, obj), [])
    if area == 'dave':
        return ['wrong'] + {0: ['downgrade'], 1: ['ready', 'timeout'], 2: ['upgrade'], 3: ['reset']}[abstract(area, obj)]
    if obj.closed is not None:
        return ['restart']
    return ['identify', 'token', 'legacy', 'resume', 'beat', 'select', 'speak', 'audio', 'unknown', 'mode', 'tcp'] + (
        ['cut'] if obj.authenticated else []
    )


def request(rules, action):
    if action == 'restart':
        rules = connected()
        return rules, rules.open()
    if action == 'cut':
        rules.close(4015)
        return rules, rules.open()
    choice = dict(address='127.0.0.1', port=1234, mode='old' if action == 'mode' else MODE)
    select = Frame(1, dict(protocol='tcp' if action == 'tcp' else 'udp', data=choice))
    frame = {
        'identify': auth(rules),
        'token': auth(rules, token='stale'),
        'legacy': auth(rules, max_dave_protocol_version=0),
        'resume': auth(rules, 7),
        'beat': Frame(3, dict(t=42, seq_ack=-1)),
        'select': select,
        'mode': select,
        'tcp': select,
        'speak': Frame(5, dict(speaking=1, delay=0, ssrc=1)),
        'unknown': Frame(500, {}),
    }[action]
    return rules, rules.receive(frame.wire())


def step(area, obj, action):
    if area == 'place':
        obj.state_first = action != 'reverse'
        channel = None if action == 'leave' else 2 if obj.channel == '1' else 1
        events = obj.join(channel, full=action in ('override', 'full'), move_members=action == 'override')
        return obj, [1 if kind == STATE else 2 for kind, _ in events]
    if area == 'group':
        if action in ('welcome', 'commit'):
            replies = [obj.prepare(4, 1, op=30 if action == 'welcome' else 29, message=b'mls')]
        elif action == 'sole':
            replies = obj.sole()
        else:
            try:
                replies = obj.answer(31 if action == 'invalid' else 23, 3 if action == 'stale' else 4)
            except ValueError:
                return obj, [-1]
    elif action == 'audio':
        header = struct.pack('>BBHII', 128, 120, 0, 0, 1)
        nonce = struct.pack('>I', len(obj.audio))
        body = nacl.secret.Aead(KEY).encrypt(b'\xf8\xff\xfe', header, nonce + bytes(20)).ciphertext
        replies = obj.udp(header + body + nonce, ('127.0.0.1', 1234))
        if not replies:
            assert obj.audio[-1] == b'\xf8\xff\xfe'
            return obj, [100]
    elif area == 'session':
        obj, replies = request(obj, action)
    elif area == 'buffer':
        if action == 'emit':
            frame = obj.send(5, dict(user_id='10', ssrc=2, speaking=1))
            return obj, [frame.seq]
        if action == 'evict':
            obj.buffer.evict(obj.buffer.floor + 1)
            return obj, []
        obj.close(4015)
        obj.open()
        ack = ACKS.index(action) or -1
        replies = obj.receive(auth(obj, 7, seq_ack=ack).wire())
        if isinstance(replies[0], Close):
            assert obj.generation is None
            return initial(area), [replies[0].code]
        assert replies[0].data is None
        return obj, [replies[0].op, *(f.seq for f in replies[1:])]
    elif action == 'wrong':
        try:
            replies = obj.answer(23, 6)
        except ValueError:
            return obj, [-1]
    elif action == 'downgrade':
        replies = [obj.prepare(5, 0)]
    elif action == 'ready':
        replies = obj.answer(23, 5)
    elif action == 'timeout':
        replies = obj.advance(expired=True)
    elif action == 'upgrade':
        replies = [obj.prepare_epoch(1)]
    else:
        replies = obj.sole()
    return obj, [f.code if isinstance(f, Close) else f.op for f in replies]


def test_complete_graph():
    graph = Path(__file__).resolve().parents[1] / 'specs/fakes-voice/graph.json'
    rows = json.loads(graph.read_text())
    queue = deque((i, initial(row[0])) for i, row in enumerate(rows) if row[3] == 'start')
    visited = set()
    while queue:
        index, obj = queue.popleft()
        area, state, _, _, _, edges = rows[index]
        assert abstract(area, obj) == state
        if index in visited:
            continue
        visited.add(index)
        targets = {rows[j][3]: j for j in edges}
        assert len(targets) == len(edges)
        assert set(choices(area, obj)) == targets.keys()
        for action, j in targets.items():
            after, output = step(area, deepcopy(obj), action)
            assert [area, abstract(area, after), state, action, output] == rows[j][:5]
            queue.append((j, after))
    assert visited == set(range(len(rows)))
