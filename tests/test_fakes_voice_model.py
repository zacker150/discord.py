"""Drive one real session along each path from the bounded model's initial states."""

import json
import random
from collections import deque
from copy import deepcopy
from pathlib import Path

from fakes.voice import BOT, HOST, KEY, MODE, STATE, Close, Frame, Group, Peer, Placement, VoiceRules, host_of
from test_fakes_voice import audio, check_events, login, schema, select


ACKS = ['none', 'one', 'two', 'three']
START = [0] * 5
OTHER = 2  # The SSRC of somebody else


class Trace:
    def __init__(self, area):
        self.area = area
        self.place = Placement()
        self.rules = VoiceRules(self.place, lambda: 0, legacy=area == 'dave')
        self.waiting = {}
        self.credentials = {}
        self.generation = 0
        self.token = 't0'
        self.pushed = False
        self.inputs, self.errors, self.packets, self.nonces = [], [], [], []
        self.audio_start = 0
        self.ssrc = -3
        self.opened = False
        self.history = []
        if area != 'place':
            events = self.place.join(100)
            check_events(events)
            assert [k for k, _ in events] == [STATE, 'VOICE_SERVER_UPDATE']

    def state(self):
        r, t = self.rules, self.rules.dave
        assert r.received == self.inputs and r.violations == self.errors
        assert r.datagrams == self.packets and not r.dropped
        assert r.nonces == self.nonces and r.audio == [b'\xf8\xff\xfe'] * len(self.nonces)
        if self.area == 'place':
            p = self.place
            assert p.generation == self.generation and p.token == self.token
            assert p.session == 's1'
            stale = 3 if self.pushed else 2
            socket = (1 if r.generation == p.generation else stale) if r.authenticated and p.channel else 0
            return [
                int(p.channel or 0),
                int(1 in self.waiting),
                int(2 in self.waiting),
                socket,
                {HOST: 0, None: 1, 'new': 2}[host_of(p.endpoint)],
            ]
        if not self.opened:
            return START
        if self.area == 'session':
            buf = r.buffer
            assert t.pending == (7 if buf.sent >= 2 else None)
            assert not r.wants and not r.commits and not r.package
            if r.authenticated:
                assert r.generation == self.place.generation and t.version == 1
            if r.closed is not None:
                assert not r.authenticated
            assert list(buf.history) == [event(i) for i in range(buf.floor + 1, buf.sent + 1)]
            assert len(r.speaking) == len(r.announced)
            said = {None: 0, self.ssrc: 1, OTHER: 2}[r.announced[-1] if r.announced else None]
            if r.mode:
                assert r.mode == MODE and r.source == (HOST, 5555)
                assert r.chosen == dict(address=HOST, port=5555, mode=MODE)
            phase = 3 if r.mode else 2
            if r.closed is not None:
                phase = 8
            elif not r.authenticated:
                phase = 1 if r.generation is None else phase + 3
            return [phase, buf.sent, buf.floor, buf.acked, len(r.audio) - self.audio_start + 3 * said]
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
        assert t.membership_ids == ({t.epoch} if t.epoch and not t.readd else set())
        assert not t.readd or t.pending is None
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
        p, sent, floor, ack, media = self.state()
        said, count = divmod(media, 3)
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
                        result += ['move', 'reverse', 'push']
                if host == 1:
                    result.append('host')
            if socket > 1:
                result += ['oldBeat', 'oldResume', 'oldToken', 'newResume']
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
                result += ['select', 'tcp', 'mode', 'duplicate']
            if p in (2, 3):
                if said != 1:
                    result.append('speak')
                if said != 2 and not sent:
                    result.append('misspeak')
            if p == 3:
                result.append('again')
                if said != 1 or count < 2:
                    result.append('audio')
            if p in (3, 6) and said == 1:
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
            self.credentials = {'oldToken': login(p), 'oldResume': login(p, 7)}
            return r.open() + self.receive(self.credentials['oldToken'])
        if action == 'oldBeat':
            return self.receive(Frame(3, dict(t=42)).wire())
        if action in ('oldResume', 'oldToken', 'newResume'):
            raw = login(p, 7) if action == 'newResume' else self.credentials[action]
            return r.close(4015) + r.open() + self.receive(raw)
        if action == 'full':
            assert p.join(2, full=True) == []
            return []
        if action != 'same':
            self.generation += 1
            self.pushed = action == 'push'
            if action not in ('push', 'leave'):
                self.token = f't{self.generation}'
        if action == 'same':
            events = p.join(p.channel)
        elif action == 'leave':
            events = p.join(None)
            if r.authenticated:
                assert r.close(4014) == [Close(4014)]
        else:
            prior, name = p.token, p.endpoint
            if action in ('null', 'host'):
                events = [p.allocate(None if action == 'null' else 'new')]
            else:
                p.state_first = action != 'reverse'
                override = action == 'override'
                data = dict(guild_id=p.guild, channel_id=2 if p.channel else 1, self_mute=False, self_deaf=False)
                events = p.update(data, full=override, move_members=override, requested=action == 'push')
                assert (p.endpoint != name) == (self.generation > 1)
            assert (p.token == prior) == (action == 'push')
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
            return r.open() + self.receive(login(p))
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
            replies = self.receive(login(p, 7, seq_ack=ACKS.index(action) or -1))
            if isinstance(replies[0], Close):
                assert len(replies) == 1 and r.generation is None
                return replies
            assert replies[0] == Frame(9, None)
            for f in replies[1:]:
                assert f.wire() == event(f.seq).wire()
            return [9] + [f.seq for f in replies[1:]]
        if action == 'audio':
            count = len(r.audio)
            nonce = count - self.audio_start
            self.packets.append(audio(MODE, b'\xf8\xff\xfe', nonce, ssrc=self.ssrc))
            replies = r.udp(self.packets[-1], (HOST, 5555))
            if replies:
                assert len(r.audio) == count
                return replies
            assert len(r.audio) == count + 1 and r.audio[-1] == b'\xf8\xff\xfe'
            self.nonces.append(nonce.to_bytes(4, 'big'))
            return [100]
        if action in ('speak', 'misspeak'):
            ssrc = self.ssrc if action == 'speak' else OTHER
            return self.receive(Frame(5, dict(ssrc=ssrc, delay=0, speaking=1)).wire())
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
        return self.receive(raw)

    def membership(self, action):
        r, t = self.rules, self.rules.dave
        frames: list = []
        if action in ('welcome', 'commit', 'downgrade'):
            self.opened = True
            self.history = []
            frames = r.open() + self.receive(login(r.place)) + self.receive(select())
            assert not r.group
            if action == 'downgrade':
                return frames + r.emit([r.dave.prepare(5, 0)])
            Group(r)
        if action in ('welcome', 'commit', 'fresh', 'replace'):
            g = r.group
            assert g is not None
            bot = Peer(g.mls, BOT, 100)
            assert self.receive(b'\x1a' + bot.key_package) == [] and r.package == bot.key_package
            if action == 'commit':
                proposals = g.propose(add=g.alice.key_package)
                frames.append(r.send(27, proposals))
                result = bot.commit(proposals)
                assert result and result.welcome
                replies = self.receive(b'\x1c' + result.commit + result.welcome)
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
        return self.receive(Frame(op, dict(transition_id=tid)).wire())

    def receive(self, raw):
        self.inputs.append(raw)
        return self.rules.receive(raw)

    def expected_violation(self, action):
        _, _, _, ack, host = self.state()
        said = host // 3
        pushed = self.area == 'place' and ack == 3
        if action in ACKS and ACKS.index(action) < ack:
            return '4006 invalid resume sequence'
        if action == 'oldToken' and pushed:
            return None
        if action in ('oldToken', 'oldResume', 'newResume', 'unavailable'):
            if host == 1 or (action in ('oldToken', 'oldResume') and host == 0 and not pushed):
                return '4006 unknown session or unavailable server'
            if action == 'newResume' or pushed:
                return '4006 no session to resume'
            return '4004 incorrect token or user'
        return {
            'oldBeat': '4006 stale voice allocation',
            'token': '4004 incorrect token or user',
            'unknown': '4001 unknown JSON opcode',
            'premature': '4003 identify first',
            'legacy': '4017 DAVE required',
            'missing': '4006 no session to resume',
            'duplicate': '4005 already authenticated',
            'tcp': '4012 unknown transport',
            'mode': '4016 unavailable encryption mode',
            'again': '4006 second protocol selection',
            'audio': ['4020 audio before speaking', None, '4020 audio after speaking with another SSRC'][said],
            'wrong': '4020 unannounced transition',
            'unknownID': '4020 unannounced transition',
        }.get(action)

    def step(self, action):
        error = self.expected_violation(action)
        if error:
            self.errors.append(error)
        before = self.rules.buffer.sent
        replies = {'place': self.placement, 'session': self.session}.get(self.area, self.membership)(action)
        output = []
        if self.area in ('dave', 'group'):
            history = self.rules.buffer
            assert history.sent == len(history.history)
            assert list(history.history) == self.history + [f for f in replies if isinstance(f, Frame) and f.seq is not None]
            self.history = list(history.history)
        for f in replies:
            if isinstance(f, int):
                output.append(f)
            elif isinstance(f, Close):
                output.append(f.code)
            else:
                schema(f)
                if f.op == 2:
                    self.ssrc += 4  # Each login has a new one, and a resume keeps it.
                if f.op in (8, 2, 4, 6):
                    assert (
                        f
                        == {
                            8: Frame(8, dict(v=8, heartbeat_interval=41250)),
                            2: Frame(2, dict(ssrc=self.ssrc, ip=HOST, port=5000, modes=[MODE])),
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
    walks(rows, wanted)


def walks(rows, wanted):
    # Revisit cycles with the same concrete object. Bias toward retained sessions
    # and long runs of heartbeats, which breadth-first replay merges early.
    rng = random.Random(42)
    for start in sorted(wanted):
        area = rows[start][0]
        if rows[start][3] != 'start':
            continue
        prefixes = ['']
        if area == 'session':
            prefixes += ['open identify select speak emit emit emit ' + 'cut one ' * n for n in range(2, 5)]
            prefixes += ['open identify select speak ' + 'cut none ' * n for n in range(3, 6)]
            prefixes += ['open identify select ' + 'beat ' * n + 'speak' for n in (8, 16, 32)]
            prefixes += ['open identify misspeak cut none select speak audio misspeak ' + 'cut none ' * 3 + 'speak audio']
        if area == 'place':
            prefixes += [
                'join state server attach null server ' + middle + 'leave join state server attach'
                for middle in ('', 'host server ')
            ]
        for prefix in prefixes:
            index, trace = start, Trace(area)
            for label in prefix.split() + [None] * (8 if area == 'group' else 96):
                edges = {rows[j][3]: j for j in rows[index][5]}
                index = edges[label or rng.choice(list(edges))]
                _, target, before, action, output, _ = rows[index]
                assert trace.state() == before
                assert trace.step(action) == output
                assert trace.state() == target
