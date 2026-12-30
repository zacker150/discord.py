"""Ownership, fault controls and recovery across wire and adapter boundaries."""

import asyncio
import json
import socket
import threading

import aiohttp
import pytest

from discord.voice_state import SocketReader
from fakes.voice import (
    AES,
    BOT,
    DISCOVERY,
    HOST,
    MODE,
    Buffer,
    Call,
    Close,
    Frame,
    Group,
    Peer,
    Placement,
    VoiceRules,
    VoiceServer,
)
from test_fakes_voice import audio, login, select, session, speak, wait


def test_history():
    r = session()
    data = dict(user_ids=['10'])
    sent = r.send(11, data)
    original = sent.wire()
    data['user_ids'].append('11')
    sent.data['user_ids'].append('12')
    r.close(4015)
    r.open()
    assert r.receive(login(r.place, 7))[-1].wire() == original
    b = Buffer()
    for i in range(65537):
        b.send(25, b'event')
    b.acknowledge(1)
    assert b.acked == 65537
    r = session(missed=4009)
    r.send(13, dict(user_id='10'))
    r.buffer.evict(1)
    r.open()
    assert r.receive(login(r.place, 7)) == [Close(4009)]


def test_policy():
    r = session(heartbeat_timeout=0)
    for code in (4009, 4021):
        r.open()
        assert r.receive(login(r.place))[0].op == 2
        r.close(code)
        assert r.generation is None
    r.open()
    assert r.tick() == [Close(4009)]
    r = session()
    for v in (7, 4):
        assert r.open(v) == [Frame(8, dict(v=v, heartbeat_interval=41250))]
        assert r.receive(login(r.place))[0].op == 2
        assert r.send(11, dict(user_ids=['10'])).seq is None
    assert r.receive(Frame(15, {'any': 0}).wire()) == [Close(4020)]
    r = session(reuse_allocation=False)
    r.close(4006)
    r.open()
    assert r.receive(login(r.place)) == [Close(4006)]
    p = Placement(rotate_session=False)
    p.join(1)
    original = p.session
    p.join(2)
    assert p.session == original
    r = VoiceRules(p, lambda: 0, hello_first=False, numbered=(), close_codes={'invalid JSON': 4002})
    assert r.open() == []
    assert [f.op for f in r.receive(login(p))] == [8, 2]
    assert r.send(13, dict(user_id='10')).seq is None
    assert r.receive(Frame(15, {'0': 0}).wire()) == [] and not r.wanted(0)
    with pytest.raises(ValueError):
        r.send(11, dict(user_ids=1))
    assert r.receive('{') == [Close(4002)]
    r = VoiceRules(p, lambda: 0, hello_first=False, numbered={2, 4, 8}, bare_packages=False)
    assert r.open() == []
    assert [f.seq for f in r.receive(login(p))] == [1, 2]
    assert r.receive(select())[0].seq == 3
    package = Peer(Group(r).mls, BOT, 2).key_package
    assert r.receive(b'\x1a' + package) == [Close(4020)] and 'wrapper' in r.violations[-1]


def test_transition_history():
    r = session(legacy=True)
    g = Group(r)
    bot = Peer(g.mls, BOT, 100)
    assert r.receive(b'\x1a' + bot.key_package) == [Close(4020)]
    r.open()
    r.receive(login(r.place))
    assert r.group is None
    r.receive(select())
    g = Group(r)
    t = r.dave
    bot = Peer(g.mls, BOT, 100)
    assert r.receive(b'\x1a' + bot.key_package) == []
    g.admit(0, corrupt=True)
    assert t.version == 1 and t.pending is None and t.epoch == 1
    assert r.receive(Frame(31, dict(transition_id=0)).wire()) == [] and t.readd
    assert r.receive(b'\x1a' + Peer(g.mls, BOT, 100).key_package) == []
    g.admit(42, corrupt=True)
    assert t.advance(expired=True) == [Frame(22, dict(transition_id=42))]
    assert r.receive(Frame(31, dict(transition_id=42)).wire()) == [] and t.readd
    t.prepare(43, 0)
    with pytest.raises(ValueError):
        t.prepare(44, 0)
    assert t.answer(23, 43) == [Frame(22, dict(transition_id=43))]
    assert t.epoch == g.epoch == g.alice.dave.epoch == 0
    assert not t.readd and not t.membership_ids
    t.prepare_epoch(1)
    t.prepare(45, 1)
    assert r.receive(Frame(31, dict(transition_id=45)).wire()) == [Close(4020)]
    r = session(immediate_membership=False)
    with pytest.raises(ValueError):
        r.dave.prepare(0, 1, op=30, message=b'event')


def test_reset_group():
    r = session()
    r.receive(select())
    g = Group(r)
    assert r.receive(b'\x1a' + Peer(g.mls, BOT, 100).key_package) == []
    g.admit(42)
    assert r.receive(Frame(23, dict(transition_id=42)).wire()) == [Frame(22, dict(transition_id=42), 2)]
    assert speak(r) == []
    assert r.udp(audio(MODE), (HOST, 5555)) == [Close(4020)]
    assert 'unencrypted' in r.violations[-1]
    alice = g.alice
    g.propose(remove=1)
    assert r.dave.sole() == [
        Frame(24, dict(epoch=1, protocol_version=1)),
        Frame(21, dict(protocol_version=1, transition_id=0)),
    ]
    assert g.epoch == 0 and not g.proposals and not g.additions and g.alice is not alice
    assert int.from_bytes(g.propose(add=g.alice.key_package)[16:24], 'big') == 0


def test_media():
    addr = (HOST, 5555)
    packet = audio(MODE)
    r = session(legacy=True, peer_version=0)
    r.receive(select())
    speak(r)
    r.place.join(101)
    assert r.udp(packet, addr) == [] and r.dropped == [(packet, addr)] and not r.audio
    r = session(late_media='violation')
    assert r.udp(packet, addr) == [] and r.violations == ['UDP without a current session']
    r = session(legacy=True, peer_version=0, aes=True)
    r.receive(select(AES))
    speak(r)
    for i in range(2):
        assert r.udp(audio(AES, nonce=i), addr) == []
    assert r.audio == [b'hello', b'hello']


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
async def test_replacement(memory):
    async with VoiceServer(memory=memory) as server:
        server.place.join(100)

        async def connect():
            ws = await server.connect('wss://' + server.endpoint + '/?v=8')
            assert json.loads((await ws.receive()).data)['op'] == 8
            await ws.send_str(login(server.place))
            assert json.loads((await ws.receive()).data)['op'] == 2
            return ws

        first = await connect()
        old = server.link
        current = await connect()
        old.end(4014)
        await first.close()
        with pytest.raises(ConnectionResetError):
            await old.send_str(select())
        await current.send_str(Frame(3, dict(t=8)).wire())
        assert json.loads((await current.receive()).data) == dict(op=6, d=dict(t=8))
        assert server.link.authenticated and not old.authenticated and server.owner is server.link
        await current.close()
        if memory:
            assert not server.rules.authenticated and server.rules.closed == 1000
            with pytest.raises(ConnectionResetError):
                await current.send_str(select())
        await wait(lambda: server.owner is None)


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
@pytest.mark.parametrize('gate', ['handshake', 2])
async def test_end_overtakes_hold(memory, gate):
    async with VoiceServer(memory=memory) as server:
        server.place.join(100)
        server.gates[gate].clear()
        ws = await server.connect('wss://' + server.endpoint + '/?v=8')
        await ws.receive()
        await ws.send_str(login(server.place))
        await wait(lambda: server.link.received)
        assert server.link.authenticated == (gate == 2)
        pending = asyncio.create_task(ws.receive())
        await asyncio.sleep(0)
        server.link.end(4014)
        msg = await asyncio.wait_for(pending, 5)
        assert msg.type == aiohttp.WSMsgType.CLOSE and msg.data == 4014
        await ws.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('gate', ['handshake', 2, 4])
async def test_move_during_hold(gate):
    async with VoiceServer(memory=True) as server:
        server.place.join(100)
        server.gates[gate].clear()
        ws = server.accept(8)
        await ws.receive()
        await ws.send_str(login(server.place))
        if gate == 4:
            await ws.receive()
            await ws.send_str(select())
        server.place.join(101)
        server.gates[gate].set()
        assert (await asyncio.wait_for(ws.receive(), 5)).data == 4006
        assert not server.rules.authenticated


@pytest.mark.asyncio
async def test_late_audio():
    async with VoiceServer(memory=True, legacy=True, peer_version=0) as s:
        old, new = (HOST, 5555), (HOST, 7777)
        s.datagram_received(b'x', old)
        s.place.join(100)
        a = s.accept(8)
        await a.send_str(login(s.place))
        request = DISCOVERY.pack(1, 70, 1, b'', 0)
        s.datagram_received(request, old)
        await a.send_str(select())
        a.end(4015)
        b = s.accept(8)
        packet = audio(MODE)
        s.datagram_received(packet, old)
        await b.send_str(login(s.place, 7))
        assert s.rules.authenticated and s.rules.source == old
        b.end(4006)
        c = s.accept(8)
        await c.send_str(login(s.place))
        s.datagram_received(packet, old)
        s.datagram_received(request, new)
        await c.send_str(select(port=7777))
        await c.send_str(Frame(5, dict(ssrc=1, delay=0, speaking=1)).wire())
        s.datagram_received(packet, old)
        s.datagram_received(packet, new)
        assert s.rules.dropped == [(b'x', old)] + [(packet, old)] * 3
        assert s.rules.audio == [b'hello'] and s.rules.authenticated


@pytest.mark.asyncio
async def test_host_change():
    loop = asyncio.get_running_loop()
    async with VoiceServer(sees_port=1111) as old, VoiceServer(place=old.place, sees_port=2222) as new:
        assert old.endpoint == old.place.endpoint != new.endpoint
        old.place.join(100)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
            client.bind((HOST, 0))
            client.setblocking(False)
            for host in (old, new):
                if host is new:
                    assert new.allocate()[1]['endpoint'] == new.endpoint
                ws = host.accept(8)
                await ws.send_str(login(host.place))
                host.gates['udp'].clear()
                client.sendto(DISCOVERY.pack(1, 70, 1, b'', 0), (HOST, host.rules.port))
                await wait(lambda: host.delayed)
            for host, expected in ((new, 2222), (old, 1111)):
                host.answer()
                packet = await asyncio.wait_for(loop.sock_recv(client, 74), 5)
                assert DISCOVERY.unpack(packet)[-1] == expected
            assert new.rules.discovered == (HOST, 2222)


@pytest.mark.asyncio
async def test_delivery():
    async with Call(memory=True) as c:
        c.hold = True
        c.gates['sent'].clear()
        task = asyncio.create_task(c.voice_state(1, 100, self_deaf=True))
        await wait(lambda: c.pending)
        assert c.pending[0][1]['self_deaf'] and not task.done()
        c.gates['sent'].set()
        await task
        c.loss[2] = 1
        ws = c.accept(8)
        await ws.receive()
        await ws.send_str(login(c.place))
        assert ws.outbox.empty() and c.loss[2] == 0
        with pytest.raises(ValueError):
            ws.push([Frame(11, {'user_ids': None})])
    async with Call(memory=True) as c:
        await c.join()
        received = []
        c.state.add_socket_listener(received.append)
        await c.link.send_str(Frame(15, {'any': 0, '2': 100}).wire())
        c.say(b'blocked', ssrc=1)
        c.say(b'yes', ssrc=2)
        c.say(b'default')
        assert received == [b'yes', b'default']
        c.state.remove_socket_listener(received.append)
        await c.client.close()
        assert not c.open and c.gateway_close_code == 1000


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel', [True, False])
async def test_delayed_reader(monkeypatch, cancel):
    go = threading.Event()
    original = SocketReader.run

    def late(reader):
        go.wait()
        original(reader)

    monkeypatch.setattr(SocketReader, 'run', late)
    c = Call(wait_reader=cancel)
    try:
        entering = asyncio.create_task(c.__aenter__())
        await wait(lambda: hasattr(c, 'reader'))
        if cancel:
            entering.cancel()
            with pytest.raises(asyncio.CancelledError):
                await entering
            assert c.session.closed and c.udp.is_closing() and not c.runner.sites
        else:
            assert await entering is c
    finally:
        go.set()
        if not cancel:
            await wait(lambda: not c.reader._idle_paused)
            await c.__aexit__(None, None, None)
    await wait(lambda: not c.reader.is_alive())


class CarriedSequence(Exception):
    pass


@pytest.mark.asyncio
@pytest.mark.xfail(strict=True, raises=CarriedSequence, reason='Fresh Identify after a move inherits the previous seq_ack')
async def test_fresh_identify_ack():
    async with Call(memory=True, legacy=True, peer_version=0) as c:
        link = await c.join()
        link.push([c.rules.send(11, dict(user_ids=['10']))])
        await wait(lambda: c.state.ws.seq_ack == 1)
        c.queue(c.place.join(101))
        await wait(lambda: len(c.links) == 2 and c.bot.is_connected())
        assert json.loads(c.link.received[0])['op'] == 0 and c.rules.buffer.sent == 0
        payload = c.state.ws._keep_alive.get_payload()['d']
        if payload.get('seq_ack', -1) != -1:
            raise CarriedSequence(payload)


@pytest.mark.asyncio
async def test_memory_discovery():
    async with Call(memory=True, sees_port=4567) as c:
        c.gates['udp'].clear()
        joining = asyncio.create_task(c.join())
        await wait(lambda: c.delayed)
        assert not joining.done()
        c.answer()
        await joining
        assert c.rules.chosen and c.rules.chosen['port'] == 4567
