"""Wire schemas, refusal paths, real MLS peers and discord.py."""

import asyncio
import json
import struct
from typing import Any

import davey
import nacl.bindings
import nacl.exceptions
import nacl.secret
import pytest

from fakes.clock import until
from fakes.voice import (
    ADVICE,
    AES,
    BOT,
    HOST,
    KEY,
    MODE,
    SERVER,
    STATE,
    Call,
    Close,
    Frame,
    Group,
    Peer,
    Placement,
    Reader,
    Transitions,
    VoiceRules,
    validate_package,
    vec,
)


def schema(frame):
    """Independent field tables for server frames. Reject bool where an integer is required."""
    op, data = frame.op, frame.data
    wire = frame.wire()
    if op in (25, 27, 29, 30):
        assert isinstance(wire, bytes)
        assert struct.unpack('>HB', wire[:3]) == (frame.seq, op)
        assert wire[3:] == data
        body = Reader(data)
        if op == 25:
            assert len(body.vector()) == 65 and body.number(2) == 1 and body.vector()
        elif op == 27:
            assert body.number(1) in (0, 1) and body.vector()
        else:
            assert 0 <= body.number(2) < 65536 and body.take(len(data) - 2)
        body.end()
        return
    envelope = json.loads(wire)
    assert envelope['op'] == op and envelope['d'] == data
    if frame.seq is not None:
        assert type(envelope['seq']) is int and 0 <= envelope['seq'] < 65536
    if op == 9:
        assert data is None
        return
    fields = {
        2: dict(ip=str, port=int, ssrc=int, modes=list),
        4: dict(mode=str, secret_key=list, dave_protocol_version=int),
        5: dict(user_id=str, ssrc=int, speaking=int),
        6: dict(t=int),
        8: dict(v=int, heartbeat_interval=int),
        11: dict(user_ids=list),
        13: dict(user_id=str),
        21: dict(protocol_version=int, transition_id=int),
        22: dict(transition_id=int),
        24: dict(protocol_version=int, epoch=int),
    }
    assert {k: type(v) for k, v in data.items()} == fields[op]
    if op == 2:
        assert MODE in data['modes'] and set(data['modes']) <= {MODE, AES}
    if op == 4:
        assert data['mode'] in (AES, MODE)
        assert len(data['secret_key']) == 32 and all(type(x) is int and 0 <= x < 256 for x in data['secret_key'])
    if op == 11:
        assert data['user_ids'] and all(type(x) is str and x.isdecimal() for x in data['user_ids'])


def check_events(events):
    for name, body in events:
        if name == STATE:
            assert set(body) == {
                'guild_id',
                'channel_id',
                'user_id',
                'session_id',
                'request_to_speak_timestamp',
                'mute',
                'deaf',
                'self_mute',
                'self_deaf',
                'self_video',
                'suppress',
            }
            assert body['channel_id'] is None or body['channel_id'].isdecimal()
            assert body['user_id'].isdecimal() and type(body['session_id']) is str
            assert body['request_to_speak_timestamp'] is None
            assert all(type(body[k]) is bool for k in ('mute', 'deaf', 'self_mute', 'self_deaf', 'self_video', 'suppress'))
        else:
            assert name == SERVER and set(body) == {'guild_id', 'endpoint', 'token'}
            assert body['endpoint'] is None or type(body['endpoint']) is str
            assert type(body['token']) is str
        assert body['guild_id'].isdecimal()


def login(p, op=0, **extra):
    values = dict(server_id=p.guild, session_id=p.session, token=p.token)
    if op == 0:
        values.update(user_id=p.user, max_dave_protocol_version=1)
    values.update(extra)
    return Frame(op, values).wire()


def select(mode=MODE, port=5555):
    return Frame(1, dict(protocol='udp', data=dict(address=HOST, port=port, mode=mode))).wire()


def session(*, now=lambda: 0, **options) -> Any:
    place = Placement()
    place.join(100)
    rules = VoiceRules(place, now, **options)
    schema(rules.open()[0])
    schema(rules.receive(login(place))[0])
    return rules


def test_gateway():
    p = Placement()
    assert p.update({}) == [] and p.violations
    assert not p.join('oops')
    assert not p.join(100, full=True)
    first = p.join(100, full=True, move_members=True, self_mute=True)
    check_events(first)
    assert first[0][1]['self_mute'] is True
    old = login(p)
    p.state_first = False
    moved = p.update(dict(guild_id=1, channel_id=101, self_mute=False, self_deaf=False))
    check_events(moved)
    assert moved[0][1]['endpoint'] != first[1][1]['endpoint']
    assert moved[0][1]['token'] != first[1][1]['token']
    assert moved[1][1]['session_id'] == first[0][1]['session_id']
    rules = VoiceRules(p, lambda: 0)
    rules.open()
    assert rules.receive(old) == [Close(4006)]
    assert len(p.join(101)) == 1
    null = p.allocate(None)
    check_events([null])
    assert null[1]['endpoint'] is None
    rules.open()
    assert rules.receive(login(p)) == [Close(4006)]
    check_events([p.allocate(HOST)])
    rules.open()
    assert isinstance(rules.receive(login(p))[0], Frame)
    left = p.join(None)
    check_events(left)
    assert left[0][1]['channel_id'] is None
    assert rules.receive(select()) == [Close(4006)]


def test_another_gateway_session():
    """Measured: it can't leave for the one that joined. Joining the same channel brings both events."""
    p = Placement()

    def ask(channel, session):
        data = dict(guild_id=1, channel_id=channel, self_mute=False, self_deaf=False)
        return [name for name, _ in p.update(data, session=session)]

    assert ask(100, 'old') == [STATE, SERVER]
    assert ask(None, 'new') == [] and p.channel == '100'
    assert ask(100, 'new') == [STATE, SERVER] and p.session == 'new'
    assert ask(100, 'new') == [STATE]
    assert ask(None, 'new') == [STATE] and p.channel is None


def test_measured_moves():
    """One bot's calls on the real Discord. See specs/discord-behaviour.md, Session ID, token and endpoint."""
    p = Placement()
    tokens: list = []
    endpoints: list = []

    def number(names, name):
        if name not in names:
            names.append(name)
        return names.index(name) + 1

    def seen(events):
        result = []
        for name, body in events:
            if name == STATE:
                assert body['session_id'] == p.session == 's1'
                result.append(body['channel_id'])
            else:
                result.append((number(tokens, body['token']), number(endpoints, body['endpoint'])))
        return result

    def ask(channel):
        return seen(p.update(dict(guild_id=1, channel_id=channel, self_mute=False, self_deaf=False)))

    # The state event has the channel. The server event has the number of the token and of the endpoint.
    assert ask(1) == ['1', (1, 1)]
    assert ask(2) == ['2', (2, 2)]
    assert ask(3) == ['3', (3, 3)]
    assert seen(p.join(1)) == ['1', (3, 4)]
    assert seen(p.join(3)) == ['3', (3, 5)]
    assert ask(3) == ['3']
    assert ask(None) == [None]
    assert ask(1) == ['1', (4, 6)]
    assert seen(p.join(None)) == [None]
    assert ask(2) == ['2', (5, 7)]
    assert ask(None) == [None]


@pytest.mark.parametrize('requested', [False, True])
def test_login_after_a_move(requested):
    r = session()
    old = login(r.place)
    r.place.update(dict(guild_id=1, channel_id=101, self_mute=False, self_deaf=False), requested=requested)
    r.open()
    (answer,) = r.receive(old)
    if requested:
        assert answer.op == 2
    else:
        assert answer == Close(4006)
    r.open()
    assert r.receive(login(r.place))[0].op == 2


def test_server_event_alone():
    """The session ID that the bot knows already fits the new server, so it needn't wait for the state event."""
    p = Placement(state_first=False)
    state = p.join(100)[1][1]
    server = p.update(dict(guild_id=1, channel_id=101, self_mute=False, self_deaf=False))[0][1]
    r = VoiceRules(p, lambda: 0)
    r.open()
    assert r.receive(login(p, session_id=state['session_id'], token=server['token']))[0].op == 2


def test_advice():
    assert {k for k, v in ADVICE.items() if v == 'stop'} == {4014, 4021, 4022}
    assert ADVICE[4015] == 'resume' and ADVICE[4006] == 'new session'
    assert {k for k, v in ADVICE.items() if v == 'unspecified'} == {
        4001,
        4002,
        4003,
        4004,
        4005,
        4009,
        4011,
        4012,
        4016,
        4017,
        4020,
    }
    for code in ADVICE:
        assert session().close(code) == [Close(code)]


@pytest.mark.parametrize('field,code', [('user_id', 4004), ('server_id', 4011), ('session_id', 4006), ('token', 4004)])
def test_identity(field, code):
    r = session()
    r.open()
    assert r.receive(login(r.place, 0, **{field: '99'})) == [Close(code)]
    assert r.violations


def test_version():
    r = session()
    for version in (None, 3, True):
        assert r.open(version) == [Close(4020)]
    assert r.open(12) == [Frame(8, dict(v=8, heartbeat_interval=41250))]
    assert r.receive(Frame(0, {}).wire()) == [Close(4002)]
    assert r.open(4) == [Frame(8, dict(v=4, heartbeat_interval=41250))]
    r.receive(login(r.place))
    assert r.receive(Frame(3, 123).wire()) == [Frame(6, 123)]
    r.open()
    data = json.loads(login(r.place))
    del data['d']['max_dave_protocol_version']
    assert r.receive(json.dumps(data)) == [Close(4017)]
    r = session(legacy=True, peer_version=0)
    assert r.receive(select())[0].data['dave_protocol_version'] == 0
    r = session()
    r.open()
    r.receive(login(r.place, max_dave_protocol_version=8))
    assert r.receive(select())[0].data['dave_protocol_version'] == 1


def test_replay():
    r = session()
    assert r.receive(Frame(3, dict(t=0)).wire()) == [Frame(6, {'t': 0})]
    schema(r.receive(select())[0])
    for _ in range(65534):
        r.send(25, b'event')
    r.buffer.evict(65534)
    first = r.send(11, dict(user_ids=['10']))
    r.close(4015)
    second = r.send(5, dict(user_id='10', ssrc=2, speaking=1))
    third = r.send(13, dict(user_id='10'))
    assert (first.seq, second.seq, third.seq) == (65535, 0, 1)
    r.open()
    replies = r.receive(login(r.place, 7, seq_ack=65535))
    assert replies == [Frame(9, None), second, third]
    for frame in [first, *replies]:
        schema(frame)
    heartbeat = r.receive(Frame(3, dict(t=123, seq_ack=1)).wire())
    assert heartbeat == [Frame(6, dict(t=123))]
    schema(heartbeat[0])
    assert r.receive(select()) == [Close(4006)]
    r.open()
    assert r.receive(login(r.place, 7, seq_ack=1)) == [Close(4006)]


@pytest.mark.parametrize('seq', [-2, True, 1.5, 65536, 2, None])
def test_bad_ack(seq):
    r = session()
    r.send(11, dict(user_ids=['10']))
    assert r.receive(Frame(3, dict(t=1, seq_ack=seq)).wire()) == [Close(4020)]


def test_udp_and_sinks():
    r = session(sees_port=6000)
    packet = struct.pack('>HHI66x', 1, 70, 1)
    assert r.udp(packet, (HOST, 5555)) == [struct.pack('>HHI64sH', 2, 70, 1, HOST.encode(), 6000)]
    assert r.receive(select()) == [Close(4020)]
    for bad in (
        packet[:-1],
        packet + b'\0',
        struct.pack('>HHI66x', 1, 70, 2),
        struct.pack('>HHI66x', 1, 69, 1),
        packet[:-1] + b'\1',
    ):
        assert session().udp(bad, (HOST, 5555)) == [Close(4020)]
    r = session()
    assert r.wanted(10)
    assert r.receive(Frame(15, {'any': 0, '10': 100}).wire()) == []
    assert r.wanted(10) and not r.wanted(11)
    r.receive(Frame(15, {'11': 0}).wire())
    assert r.wanted(10) and not r.wanted(11) and r.wanted(12)
    assert r.receive(Frame(15, {'any': 101}).wire()) == [Close(4020)]
    assert session().receive(select(AES)) == [Close(4016)]


def audio(mode, frame=b'hello', nonce=1234, ssrc=1):
    header = struct.pack('>BBHII', 128, 120, 0, 2, ssrc)
    suffix = struct.pack('>I', nonce)
    if mode == AES:
        try:
            body = nacl.bindings.crypto_aead_aes256gcm_encrypt(frame, header, suffix + bytes(8), KEY)
        except nacl.exceptions.UnavailableError:
            pytest.skip('AES unavailable on this CPU')
    else:
        body = nacl.secret.Aead(KEY).encrypt(frame, header, suffix + bytes(20)).ciphertext
    return header + body + suffix


def speak(rules, value=1, ssrc=1):
    return rules.receive(Frame(5, dict(ssrc=ssrc, delay=0, speaking=value)).wire())


@pytest.mark.parametrize('mode', [AES, MODE])
def test_transport(mode):
    packet = audio(mode)
    addr = (HOST, 5555)
    r = session(legacy=True, peer_version=0, aes=True)
    schema(r.receive(select(mode))[0])
    assert speak(r) == []
    assert r.udp(bytearray(packet), addr) == []  # as discord.py sends it
    assert r.audio == [b'hello'] and r.nonces == [packet[-4:]]
    assert r.udp(packet[:-4] + bytes(4), addr) == [Close(4020)]
    for mask in (None, 0, 1):
        r = session(aes=True)
        r.receive(select(mode))
        if mask is not None:
            speak(r, mask)
        assert r.udp(packet, addr) == [Close(4020)]
        assert ('before speaking' if mask is None else 'unencrypted') in r.violations[-1]


@pytest.mark.parametrize('value', [0, 1])
def test_early_speaking(value):
    """Measured (specs/discord-behaviour.md, SPEAKING): one before Select Protocol counts."""
    r = session(legacy=True, peer_version=0)
    assert speak(r, value) == [] and r.speaking == [value] and r.announced == [1]
    assert r.receive(select())[0].op == 4
    assert r.udp(audio(MODE), (HOST, 5555)) == [] and r.audio == [b'hello']
    assert not r.violations


@pytest.mark.parametrize('announced', [[2], [1, 2], [2, 1], [2, 2, 1], [1, 2, 1]])
@pytest.mark.parametrize('early', [False, True])
@pytest.mark.parametrize('flags', [0, 1])
def test_last_announced_ssrc(announced, early, flags):
    """Measured (specs/discord-behaviour.md, SPEAKING): nothing closes the connection. The last SSRC decides what is heard."""
    r = session(legacy=True, peer_version=0)
    if not early:
        r.receive(select())
    for ssrc in announced[:-1]:
        assert speak(r, ssrc=ssrc) == []
    assert speak(r, flags, announced[-1]) == []  # Without flags it sets the SSRC, too.
    if early:
        r.receive(select())
    assert r.authenticated and not r.violations and r.announced == announced
    replies = r.udp(audio(MODE), (HOST, 5555))
    if announced[-1] == 1:
        assert replies == [] and r.audio == [b'hello']
    else:
        assert replies == [Close(4020)] and not r.audio
        assert r.violations == ['4020 audio after speaking with another SSRC']


def test_ssrc_of_each_session():
    r = session(legacy=True, peer_version=0)
    seen = [r.ssrc]
    for _ in range(2):
        r.close(4015)
        r.open()
        assert r.receive(login(r.place, 7))[0].op == 9 and r.ssrc == seen[-1]
        speak(r, ssrc=r.ssrc)
        r.close(4006)
        r.open()
        ready = r.receive(login(r.place))[0]
        assert ready.data['ssrc'] == r.ssrc > seen[-1]
        assert r.announced == []
        seen.append(r.ssrc)
    # Another server that the same bot moves to has another one, too.
    other = VoiceRules(r.place, lambda: 0)
    other.open()
    assert other.receive(login(r.place))[0].data['ssrc'] > seen[-1]
    given = session(ssrc=7)
    assert given.ssrc == 7
    given.close(4006)
    given.open()
    assert given.receive(login(given.place))[0].data['ssrc'] == 7


def test_epochs():
    now = [1.0]
    t = Transitions(lambda: now[0], 1, timeout=1.5, allow_legacy=True)
    t.others_ready = False
    schema(t.prepare(65535, 0))
    assert t.answer(23, 65535) == []
    assert t.version == 1 and t.pending == 65535
    now[0] = 2.5
    assert t.advance() == [Frame(22, dict(transition_id=65535))]
    assert t.version == 0
    schema(t.prepare_epoch(1))
    assert t.version == 0
    for frame in t.sole():
        schema(frame)
    assert t.pending is None and t.version == 1
    assert t.prepare_epoch(4).data['epoch'] == 4
    with pytest.raises(ValueError):
        session().dave.prepare(1, 0)


def test_package_and_recovery():
    r = session()
    r.receive(select())
    g = Group(r)
    for f in g.start():
        schema(f)
    bot = Peer(g.mls, BOT, 100)
    package = bot.key_package
    validate_package(package, BOT)
    for bad in [package[:-1], package[:-1] + bytes([package[-1] ^ 1]), package + b'\0', g.alice.key_package]:
        with pytest.raises(ValueError):
            validate_package(bad, BOT)
    assert r.receive(bytes([26]) + package) == []
    schema(g.admit(1, corrupt=True)[0])
    assert r.receive(Frame(31, dict(transition_id=1)).wire()) == []
    assert r.dave.readd
    bot = Peer(g.mls, BOT, 100)
    assert r.receive(bytes([26]) + bot.key_package) == []
    welcome = g.admit(2)[0]
    schema(welcome)
    bot.enter(welcome=welcome.data[2:])
    assert sorted(map(int, bot.dave.get_user_ids())) == [10, BOT]
    assert r.receive(Frame(23, dict(transition_id=2)).wire()) == [Frame(22, dict(transition_id=2), 6)]
    assert g.alice.hears(bot.dave.encrypt_opus(b'\xfchello')) == b'\xfchello'
    assert not r.dave.readd
    assert r.receive(bytes([26]) + package) == [Close(4020)]


def test_first_valid_commit():
    r = session()
    r.receive(select())
    g = Group(r)
    bot = Peer(g.mls, BOT, 100)
    assert r.receive(bytes([26]) + bot.key_package) == []
    proposals = g.propose(add=g.alice.key_package)
    schema(r.send(27, proposals))
    result = bot.commit(proposals)
    assert result is not None and result.welcome
    packet = bytes([28]) + result.commit + result.welcome
    response = r.receive(packet)
    schema(response[0])
    assert response[0].op == 29 and response[0].data == b'\0\1' + result.commit
    assert r.receive(packet) == []
    assert g.epoch == 1 and len(r.commits) == 1
    assert r.receive(Frame(23, dict(transition_id=1)).wire())[0].op == 22
    g.propose(remove=0)
    ref = next(iter(g.proposals))
    revoke = g.revoke(ref)
    schema(revoke)
    assert revoke.data == b'\1' + vec(vec(ref)) and not g.proposals


async def wait(predicate):
    await asyncio.wait_for(until(predicate), 15)


@pytest.mark.asyncio
async def test_hold_and_reverse():
    async with Call(memory=True) as c:
        c.hold = True
        c.gates[4].clear()
        join = asyncio.create_task(c.join())
        await wait(lambda: len(c.pending) == 2)
        c.arrive(c.pending[-1])
        assert not c.links
        c.arrive(c.pending[0])
        await wait(lambda: c.rules.mode)
        assert not join.done()
        c.gates[4].set()
        await join
        assert c.bot.is_connected()
        c.hold = False
        c.queue(c.place.join(101))
        await wait(lambda: len(c.links) == 2 and c.bot.is_connected())
        assert c.bot.channel.id == 101 and c.rules.generation == c.place.generation


@pytest.mark.asyncio
async def test_violation_fails_cleanup():
    with pytest.raises(AssertionError, match='unknown JSON opcode'):
        async with Call(memory=True) as c:
            await c.join()
            await c.link.send_str('{"op": 77}')


class MissingTransition(Exception):
    pass


@pytest.mark.asyncio
async def test_bot_audio():
    async with Call() as c:
        link = await c.join()
        await wait(lambda: c.rules.package)
        g = Group(c.rules)
        link.push(g.start() + g.admit(12))
        await wait(lambda: c.state.ws.seq_ack == 5)
        if not c.state.can_encrypt:
            raise MissingTransition('welcome and execute received, but no sending key')
        await c.state.ws.speak()
        await wait(lambda: c.rules.speaking[-1] == 1)
        c.bot.send_audio_packet(b'\xfchello', encode=False)
        await wait(lambda: c.rules.audio)
        assert g.alice.hears(c.rules.audio[-1]) == b'\xfchello'
        for frame in link.sent:
            schema(frame)


class Retried(Exception):
    pass


@pytest.mark.asyncio
async def test_4021_during_reconnect(monkeypatch):
    monkeypatch.setattr('discord.voice_state.ExponentialBackoff.delay', lambda self: 0)
    async with Call(memory=True) as c:
        link = await c.join()
        runner = c.state._runner
        c.plan.append(4021)
        link.end(4006)
        await wait(lambda: len(c.links) == 2)
        await wait(lambda: runner.done() or len(c.links) > 2)
        if len(c.links) > 2:
            await wait(c.bot.is_connected)
            raise Retried('opened a third socket after rate limiting')
        assert not c.bot.is_connected()


def test_strict_wire():
    for raw, code in [(b'', 4001), (b'\x1b', 4001), ('null', 4020), ('{', 4020), (Frame(26, {}).wire(), 4001)]:
        assert session().receive(raw) == [Close(code)]
    for data in (
        dict(ssrc=-1, speaking=1, delay=0),
        dict(ssrc=2**32, speaking=1, delay=0),
        dict(ssrc='1', speaking=1, delay=0),
        dict(ssrc=1, speaking=8, delay=0),
        dict(ssrc=1, speaking=1, delay=2),
    ):
        r = session()
        r.receive(select())
        assert r.receive(Frame(5, data).wire()) == [Close(4020)]
    r = session()
    r.receive(select())
    speak(r)
    packet = audio(MODE, b'\xf8\xff\xfe')
    assert r.udp(packet, (HOST, 5555)) == []
    assert r.udp(packet, (HOST, 5555)) == [Close(4020)]
    r = session()
    r.receive(select())
    speak(r)
    assert r.udp(b'\x80\x79' + packet[2:], (HOST, 5555)) == [Close(4020)]
    r = session()
    r.receive(select())
    speak(r)
    assert r.udp(packet[:8] + bytes(4) + packet[12:], (HOST, 5555)) == [Close(4020)]
    assert 'RTP header' in r.violations[-1]
    r = session()
    r.send(11, dict(user_ids=['10']))
    assert r.receive(Frame(3, dict(t=1, seq_ack=1)).wire()) == [Frame(6, dict(t=1))]
    assert r.receive(Frame(3, dict(t=2)).wire()) == [Close(4020)]
    r = session()
    assert r.receive(Frame(3, dict(t=True)).wire()) == [Close(4020)]
    assert session().receive(select(port=0)) == [Close(4020)]
    assert session().receive(select('xsalsa20_poly1305')) == [Close(4016)]


def test_deadline():
    now = [0.0]
    r = session(now=lambda: now[0], heartbeat_timeout=2.0)
    now[0] = 1.0
    r.receive(Frame(3, dict(t=1)).wire())
    now[0] = 2.0
    assert not r.tick()
    now[0] = 3.0
    assert r.tick() == [Close(4009)]


def test_wire_key_package():
    r = session()
    r.receive(select())
    group = Group(r)
    bot = Peer(group.mls, BOT, 100)
    assert r.receive(bytes([26, 0, 1, 0, 5]) + bot.key_package) == []
    group.admit(1, corrupt=True)
    r.receive(Frame(31, dict(transition_id=1)).wire())
    assert r.receive(bytes([26]) + bot.key_package) == [Close(4020)]
    assert 'reused' in r.violations[-1]
    lifetime = b'\1' + bytes(8) + b'\xff' * 8
    with pytest.raises(ValueError, match='lifetime'):
        validate_package(bot.key_package.replace(lifetime, bytes(17)), BOT)


def test_commit_fields():
    r = session()
    r.receive(select())
    g = Group(r)
    bot = Peer(g.mls, BOT, 100)
    result = bot.commit(g.propose(add=g.alice.key_package))
    assert result and result.welcome
    assert g.submit(result.commit.replace(next(iter(g.proposals)), bytes(32)) + result.welcome) == []
    with pytest.raises(ValueError):
        g.submit(result.commit)
    assert g.submit(result.commit[:13] + struct.pack('>Q', 1) + result.commit[21:] + result.welcome) == []
    assert r.receive(bytes([28]) + result.commit + result.welcome) == [Close(4020)]
    assert r.violations == ['4020 missing initial key package'] and not r.commits
