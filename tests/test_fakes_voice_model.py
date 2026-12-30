"""Drive one real session along each path from the bounded model's initial states."""

import json
from collections import deque
from copy import deepcopy
from pathlib import Path

from fakes.voice import BOT, HOST, KEY, MODE, STATE, Close, Frame, Group, Peer, Placement, VoiceRules
from test_fakes_voice import audio, check_events, login, schema, select, speak


ACKS = ['none', 'one', 'two', 'three']
START = [0] * 5


class Trace:
    def __init__(self, area):
        self.area = area
        self.place = Placement()
        self.rules = VoiceRules(self.place, lambda: 0, legacy=area == 'dave')
        self.waiting = {}
        self.old_token = None
        self.audio_start = 0
        self.opened = False
        if area != 'place':
            events = self.place.join(100)
            check_events(events)
            assert [k for k, _ in events] == [STATE, 'VOICE_SERVER_UPDATE']

    def state(self):
        r, t = self.rules, self.rules.dave
        if self.area == 'place':
            p = self.place
            socket = (1 if r.generation == p.generation else 2) if r.authenticated and p.channel else 0
            return [
                int(p.channel or 0),
                int(1 in self.waiting),
                int(2 in self.waiting),
                socket,
                {HOST: 0, None: 1, 'new': 2}[p.endpoint] if p.channel else 0,
            ]
        if not self.opened:
            return START
        if self.area == 'session':
            buf = r.buffer
            assert t.pending == (7 if buf.sent >= 2 else None)
            assert list(buf.history) == [event(i) for i in range(buf.floor + 1, buf.sent + 1)]
            phase = 4 if r.speaking else 3 if r.mode else 2
            if r.closed is not None:
                phase = 8
            elif not r.authenticated:
                phase = 1 if r.generation is None else phase + 3
            return [phase, buf.sent, buf.floor, buf.acked, len(r.audio) - self.audio_start]
        if r.closed is not None:
            assert r.closed == 4020
            return START
        if self.area == 'dave':
            if t.pending is not None:
                assert (t.pending, t.version, t.preparing) == (5, 1, 0)
                return [2 if t.ready else 1, 0, 0, 0, 0]
            return [4 if t.version else 3, 0, 0, 0, 0]
        g = r.group
        assert g is not None and t.version == 1 and r.package is None
        assert not g.proposals and not g.additions
        assert g.epoch == t.epoch == g.alice.dave.epoch
        if t.epoch:
            assert sorted(map(int, g.alice.dave.get_user_ids())) == [10, BOT]
        if t.pending is not None:
            assert t.pending == t.epoch and t.pending in t.membership_ids
            phase = 1
        else:
            phase = 3 if t.readd else 2 if t.epoch else 4
        return [phase, t.epoch, 0, 0, 0]

    def actions(self):
        p, sent, floor, ack, count = self.state()
        if self.area == 'place':
            _, state_pending, server_pending, socket, host = self.state()
            result = ['full']
            if state_pending:
                result.append('state')
            if server_pending:
                result.append('server')
            if not state_pending and not server_pending:
                result += ['same', 'leave'] if p else ['join', 'reverse', 'override']
                if p and not socket and host != 1:
                    result.append('attach')
                if socket == 1 and not host:
                    result.append('null')
                    if p == 1:
                        result += ['move', 'reverse']
                if host == 1:
                    result.append('host')
            if socket == 2:
                result += ['oldBeat', 'oldResume', 'oldToken']
            if host == 1 and not socket:
                result.append('unavailable')
            return result
        if self.area == 'session':
            if p == 0:
                return ['open']
            if p == 1:
                return ['identify', 'premature', 'unknown', 'token', 'legacy', 'missing']
            if p == 8:
                return ['restart']
            result = ACKS[: sent + 1] if p >= 5 else ['beat', 'cut']
            if p == 2:
                result += ['select', 'tcp', 'mode', 'speak', 'duplicate']
            if p == 3:
                result += ['speak', 'audio', 'again']
            if p == 4:
                result.append('again')
                if count < 2:
                    result.append('audio')
            if p in (4, 7):
                if sent < 3:
                    result.append('emit')
                if floor < sent:
                    result.append('evict')
            return result
        if self.area == 'group':
            return {
                0: ['welcome', 'commit'],
                1: ['accept', 'invalid', 'expire'],
                2: ['invalid', 'sole', 'unknownID'],
                3: ['unknownID'] + (['replace'] if sent < 3 else []),
                4: ['fresh'],
            }[p]
        return {
            0: ['downgrade'],
            1: ['ready', 'hold', 'timeout', 'overlap'],
            2: ['duplicateReady', 'release', 'timeout', 'overlap'],
            3: ['upgrade'],
            4: ['wrong'],
        }[p]

    def placement(self, action):
        p, r = self.place, self.rules
        if action in ('state', 'server'):
            tag = 1 if action == 'state' else 2
            name, data = self.waiting.pop(tag)
            check_events([(name, data)])
            assert (name == STATE) == (tag == 1)
            if tag == 1:
                assert data['channel_id'] == p.channel and data['session_id'] == p.session
            else:
                assert data['token'] == p.token and data['endpoint'] == p.endpoint
            return [tag]
        if action in ('attach', 'unavailable'):
            return r.open() + r.receive(login(p))
        if action == 'oldBeat':
            return r.receive(Frame(3, dict(t=42)).wire())
        if action in ('oldResume', 'oldToken'):
            raw = login(p, 7) if action == 'oldResume' else login(p, token=self.old_token)
            return r.close(4015) + r.open() + r.receive(raw)
        if action == 'full':
            assert p.join(2, full=True) == []
            return []
        if action == 'same':
            events = p.join(p.channel)
        elif action == 'leave':
            events = p.join(None)
            if r.authenticated:
                assert r.close(4014) == [Close(4014)]
            p.endpoint = HOST
        else:
            if action != 'host':
                self.old_token = p.token
            if action in ('null', 'host'):
                events = [p.allocate(None if action == 'null' else 'new')]
            else:
                p.state_first = action != 'reverse'
                events = p.join(2 if p.channel else 1, full=action == 'override', move_members=action == 'override')
            assert p.token != self.old_token
            self.waiting = {1 if name == STATE else 2: (name, data) for name, data in events}
        check_events(events)
        return [1 if name == STATE else 2 for name, _ in events]

    def session(self, action):
        r, p = self.rules, self.place
        if action == 'open':
            self.opened = True
            return r.open()
        if action == 'restart':
            self.audio_start = len(r.audio)
            return r.open() + r.receive(login(p))
        if action == 'cut':
            return r.close(4015) + r.open()
        if action == 'emit':
            expected = event(r.buffer.sent + 1)
            if expected.op == 21:
                assert r.emit([r.dave.prepare(7, 1)]) == [expected]
            else:
                assert r.send(expected.op, expected.data) == expected
            return [expected.seq]
        if action == 'evict':
            r.buffer.evict(r.buffer.floor + 1)
            return []
        if action in ACKS:
            replies = r.receive(login(p, 7, seq_ack=ACKS.index(action) or -1))
            if isinstance(replies[0], Close):
                assert len(replies) == 1 and r.generation is None
                return replies
            assert replies[0] == Frame(9, None)
            for f in replies[1:]:
                assert f.wire() == event(f.seq).wire()
            return [9] + [f.seq for f in replies[1:]]
        if action == 'audio':
            count = len(r.audio)
            replies = r.udp(audio(MODE, b'\xf8\xff\xfe', count), (HOST, 5555))
            if replies:
                assert len(r.audio) == count
                return replies
            assert len(r.audio) == count + 1 and r.audio[-1] == b'\xf8\xff\xfe'
            return [100]
        if action == 'speak':
            return speak(r)
        raw = {
            'identify': login(p),
            'duplicate': login(p),
            'missing': login(p, 7),
            'token': login(p, token='old'),
            'legacy': login(p, max_dave_protocol_version=0),
            'premature': select(),
            'select': select(),
            'again': select(),
            'mode': select('old'),
            'tcp': select().replace('udp', 'tcp'),
            'unknown': Frame(500, {}).wire(),
            'beat': Frame(3, dict(t=42, seq_ack=r.buffer.sent or -1)).wire(),
        }[action]
        return r.receive(raw)

    def membership(self, action):
        r, t = self.rules, self.rules.dave
        frames: list = []
        if action in ('welcome', 'commit', 'downgrade'):
            self.opened = True
            frames = r.open() + r.receive(login(r.place)) + r.receive(select())
            assert not r.group
            if action == 'downgrade':
                return frames + r.emit([r.dave.prepare(5, 0)])
            Group(r)
        if action in ('welcome', 'commit', 'fresh', 'replace'):
            g = r.group
            assert g is not None
            bot = Peer(g.mls, BOT, 100)
            assert r.receive(b'\x1a' + bot.key_package) == [] and r.package == bot.key_package
            if action == 'commit':
                proposals = g.propose(add=g.alice.key_package)
                frames.append(r.send(27, proposals))
                result = bot.commit(proposals)
                assert result and result.welcome
                replies = r.receive(b'\x1c' + result.commit + result.welcome)
                assert replies[0].data == b'\0\1' + result.commit
            else:
                tid = g.epoch + 1
                replies = g.admit(tid)
                assert int.from_bytes(replies[0].data[:2], 'big') == tid
                bot.enter(welcome=replies[0].data[2:])
                assert bot.dave.epoch == tid
            return frames + replies
        if action in ('sole', 'upgrade'):
            return r.emit(t.sole())
        if action in ('timeout', 'expire', 'release'):
            if action == 'release':
                t.others_ready = True
            return r.emit(t.advance(expired=action != 'release'))
        if action == 'hold':
            t.others_ready = False
        if action == 'overlap':
            try:
                t.prepare(6, 1)
            except ValueError:
                return [-1]
            raise AssertionError('overlapping transition')
        tid = 99 if action in ('unknownID', 'wrong') else 5 if self.area == 'dave' else t.epoch
        op = 31 if action in ('unknownID', 'invalid') else 23
        return r.receive(Frame(op, dict(transition_id=tid)).wire())

    def step(self, action):
        before = self.rules.buffer.sent
        replies = {'place': self.placement, 'session': self.session}.get(self.area, self.membership)(action)
        output = []
        for f in replies:
            if isinstance(f, int):
                output.append(f)
            elif isinstance(f, Close):
                output.append(f.code)
            else:
                schema(f)
                if f.op in (8, 2, 4, 6):
                    assert (
                        f
                        == {
                            8: Frame(8, dict(v=8, heartbeat_interval=41250)),
                            2: Frame(2, dict(ssrc=1, ip=HOST, port=5000, modes=[MODE])),
                            4: Frame(4, dict(mode=MODE, secret_key=list(KEY), dave_protocol_version=1)),
                            6: Frame(6, dict(t=42)),
                        }[f.op]
                    )
                    if f.op == 2:
                        before = 0
                else:
                    before += 1
                    assert f.seq == before
                    if f.op == 22:
                        assert f.data == dict(transition_id=5 if self.area == 'dave' else self.rules.dave.epoch)
                    if f.op == 21:
                        assert f.data == dict(
                            protocol_version=int(action != 'downgrade'), transition_id=5 if action == 'downgrade' else 0
                        )
                    if f.op == 24:
                        assert f.data == dict(epoch=1, protocol_version=1)
                output.append(f.op)
        return output


def event(i):
    return [
        Frame(11, dict(user_ids=['10']), 1),
        Frame(21, dict(protocol_version=1, transition_id=7), 2),
        Frame(13, dict(user_id='10'), 3),
    ][i - 1]


def test_complete_graph(areas=None):
    graph = Path(__file__).resolve().parents[1] / 'specs/fakes-voice/graph.json'
    rows = json.loads(graph.read_text())
    wanted = {i for i, row in enumerate(rows) if areas is None or row[0] in areas}
    queue = deque((i, Trace(rows[i][0]), []) for i in sorted(wanted) if rows[i][3] == 'start')
    visited = set()
    while queue:
        index, trace, path = queue.popleft()
        area, state, _, _, _, edges = rows[index]
        assert trace.state() == state, (area, path, trace.state(), state)
        if index in visited:
            continue
        visited.add(index)
        targets = {rows[j][3]: j for j in edges}
        assert len(targets) == len(edges)
        assert set(trace.actions()) == targets.keys(), (path, trace.actions(), targets)
        for action, j in targets.items():
            if area == 'group':
                # Native DaveSessions cannot be copied. Rebuild the whole prefix.
                branch = Trace(area)
                for previous in path:
                    assert branch.step(rows[previous][3]) == rows[previous][4]
                    assert branch.state() == rows[previous][1]
            else:
                branch = deepcopy(trace)
            output = branch.step(action)
            actual = [area, branch.state(), state, action, output]
            assert actual == rows[j][:5], (path, actual, rows[j][:5])
            queue.append((j, branch, path + [j]))
    assert visited == wanted and visited
