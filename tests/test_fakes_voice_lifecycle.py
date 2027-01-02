"""Ownership, fault controls and recovery across wire and adapter boundaries."""

import asyncio
import contextlib
import json
import socket
import threading
import time
from unittest.mock import patch

import aiohttp
import discord
import pytest

from discord import ConnectionClosed
from discord.gateway import DiscordVoiceWebSocket, VoiceKeepAliveHandler
from discord.voice_state import SocketReader
from fakes import payloads
from fakes.clock import fake_clock
from fakes.gateway import Gateway, Plan, Server
from fakes.voice import (
    AES,
    BOT,
    DISCOVERY,
    HOST,
    MODE,
    Call,
    Close,
    Frame,
    Group,
    Peer,
    Placement,
    VoiceServer,
)
from test_fakes_voice import audio, login, select, session, speak, wait


def test_history():
    r = session()
    data = dict(user_ids=['10'])
    sent = r.send(11, data)
    original = sent.wire()
    assert original == json.dumps(dict(op=11, d=data, seq=1))
    data['user_ids'].append('11')
    sent.data['user_ids'].append('12')
    r.close(4015)
    r.open()
    assert r.receive(login(r.place, 7))[-1].wire() == original
    r = session()
    b = r.buffer
    for i in range(65537):
        r.send(25, b'event')
    b.acknowledge(1)
    assert b.acked == 65537
    r = session()
    r.send(13, dict(user_id='10'))
    r.buffer.evict(1)
    r.open()
    assert r.receive(login(r.place, 7)) == [Close(4006)]


def test_policy():
    r = session(heartbeat_timeout=0)
    for code in (4009, 4021, 4022):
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
        assert r.receive(Frame(3, 12).wire()) == [Frame(6, 12)]
    assert r.receive(Frame(15, {'any': 0}).wire()) == [Close(4020)]
    r = session()
    assert r.receive(Frame(15, {'0': 0}).wire()) == [] and not r.wanted(0)
    with pytest.raises(ValueError):
        r.send(11, dict(user_ids=1))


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
        assert (await asyncio.wait_for(ws.receive(), 5)).data == (4006 if gate == 'handshake' else 4022)
        assert not server.rules.authenticated


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
@pytest.mark.parametrize('target', [101, None])
@pytest.mark.parametrize('others_stay, code', [(True, 4014), (False, 4022)])
async def test_departure(memory, target, others_stay, code):
    """The old channel determines the close code (specs/discord-behaviour.md, Voice)."""
    async with VoiceServer(memory=memory) as server:
        server.place.join(100)
        ws = await server.connect('wss://' + server.endpoint + '/?v=8')
        await ws.receive()
        await ws.send_str(login(server.place))
        await ws.receive()
        server.place.join(100)
        assert server.link.authenticated
        server.place.join(target, others_stay=others_stay)
        msg = await asyncio.wait_for(ws.receive(), 5)
        assert msg.type == aiohttp.WSMsgType.CLOSE and msg.data == code
        await ws.close()


@pytest.mark.asyncio
async def test_late_audio():
    async with VoiceServer(memory=True, legacy=True, peer_version=0) as s:
        old, new = (HOST, 5555), (HOST, 7777)
        s.datagram_received(b'x', old)
        s.place.join(100)
        a = s.accept(8)
        await a.send_str(login(s.place))
        s.datagram_received(DISCOVERY.pack(1, 70, 1, b'', 0), old)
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
        ssrc = s.rules.ssrc
        s.datagram_received(DISCOVERY.pack(1, 70, ssrc, b'', 0), new)
        await c.send_str(select(port=7777))
        await c.send_str(Frame(5, dict(ssrc=ssrc, delay=0, speaking=1)).wire())
        s.datagram_received(packet, old)
        s.datagram_received(audio(MODE, ssrc=ssrc), new)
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
                client.sendto(DISCOVERY.pack(1, 70, host.rules.ssrc, b'', 0), (HOST, host.rules.port))
                await wait(lambda: host.delayed)
            for host, expected in ((new, 2222), (old, 1111)):
                host.answer()
                packet = await asyncio.wait_for(loop.sock_recv(client, 74), 5)
                assert DISCOVERY.unpack(packet)[-1] == expected
            assert (HOST, 2222) in new.rules.candidates and new.asked.is_set()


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
        ws = c.accept(8)
        await ws.receive()
        await ws.send_str(login(c.place))
        assert json.loads((await ws.receive()).data)['op'] == 2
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
            await wait(c.reader._end.is_set)
            go.set()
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


@pytest.mark.asyncio
@pytest.mark.parametrize('memory, join', [(True, False), (False, False), (True, True)])
async def test_stop_before_reader_entry(monkeypatch, memory, join):
    release = threading.Event()
    run = SocketReader.run

    def delayed(reader):
        release.wait()
        run(reader)

    monkeypatch.setattr(SocketReader, 'run', delayed)
    c = Call(memory=memory, wait_reader=False)
    await c.__aenter__()
    try:
        if join:
            await c.join()
        else:
            c.state.add_socket_listener(lambda packet: None)
    finally:
        closing = asyncio.create_task(c.__aexit__(None, None, None))
        try:
            await wait(c.reader._end.is_set)
        finally:
            release.set()
        await asyncio.wait_for(closing, 10)
    assert not c.reader.is_alive() and c.session.closed


@fake_clock
async def test_reader_that_starts_late(monkeypatch):
    run = SocketReader.run

    def late(reader):
        time.sleep(0.1)
        run(reader)

    monkeypatch.setattr(SocketReader, 'run', late)
    async with Call(memory=True) as c:
        await c.join()
        assert c.state.is_connected()


@pytest.mark.asyncio
async def test_reader_that_never_stops(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(SocketReader, 'run', lambda reader: release.wait())
    c = Call(memory=True, wait_reader=False)
    c.stop_timeout = 0.1
    try:
        with pytest.raises(AssertionError, match='does not stop'):
            async with c:
                pass
        assert c.session.closed
    finally:
        release.set()


@pytest.mark.asyncio
async def test_held_move_cleanup():
    import gc

    loop = asyncio.get_running_loop()
    errors = []
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _, context: errors.append(context))
    try:
        for _ in range(4):
            async with Call(memory=True, legacy=True, peer_version=0) as c:
                await c.join()
                c.gates['handshake'].clear()
                c.queue(c.place.join(101))
                await wait(lambda: len(c.links) == 2 and c.link.pending)
            assert all(t.done() for t in c.tasks)
            assert not any(
                isinstance(t, VoiceKeepAliveHandler) and t.ws._connection is c.state for t in threading.enumerate()
            )
            await asyncio.sleep(0)
            gc.collect()
        assert not errors
    finally:
        loop.set_exception_handler(previous)


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
@pytest.mark.parametrize('move', [True, False])
async def test_cancel_exit(memory, move):
    c = Call(memory=memory, legacy=True, peer_version=0)
    before = asyncio.all_tasks()

    async def run():
        async with c:
            await c.join()
            if move:
                c.gates['udp'].clear()
                c.queue(c.place.join(101))
                await wait(lambda: c.delayed)
            task = asyncio.current_task()
            assert task is not None
            asyncio.get_running_loop().call_soon(task.cancel)

    try:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.create_task(run())
        assert not c.reader.is_alive() and c.state.socket.fileno() == -1
        assert c.session.closed and (memory or c.udp.is_closing())
        assert not any(isinstance(t, VoiceKeepAliveHandler) and t.ws._connection is c.state for t in threading.enumerate())
        assert not (asyncio.all_tasks() - before)
    finally:
        if not c.session.closed:
            await c.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
async def test_wrong_discovery_port(memory):
    select_protocol = DiscordVoiceWebSocket.select_protocol

    async def wrong_port(ws, ip, port, mode):
        await select_protocol(ws, ip, port % 65535 + 1, mode)

    async with Call(memory=memory) as c:
        c.expected.append('4020 wrong discovery address')
        with patch.object(DiscordVoiceWebSocket, 'select_protocol', wrong_port), pytest.raises(ConnectionClosed) as exc:
            await c.join(reconnect=False)
        assert exc.value.code == 4020 and c.rules.source is None


@pytest.mark.asyncio
async def test_udp_error():
    error = RuntimeError('UDP handler failed')
    with pytest.raises(AssertionError, match='UDP handler failed'):
        async with VoiceServer() as server:
            with patch.object(server.rules, 'udp', side_effect=error):
                server.datagram_received(b'x', (HOST, 5555))
    assert server.errors == [error]


@pytest.mark.asyncio
async def test_playback():
    async with Call(legacy=True, peer_version=0) as c:
        await c.join()
        await c.state.ws.speak()
        await wait(lambda: c.rules.speaking)
        for _ in range(3):
            assert c.bot.send_audio_packet(b'hello', encode=False) is True
        await wait(lambda: len(c.rules.audio) == 3)
        assert c.rules.nonces == [i.to_bytes(4, 'big') for i in range(3)]
        sequence, timestamp = c.bot.sequence, c.bot.timestamp
        with patch.object(c.state, 'send_packet', side_effect=BlockingIOError):
            assert c.bot.send_audio_packet(b'lost', encode=False) is False
        assert c.bot.sequence == sequence + 1
        assert c.bot.timestamp == timestamp + 960
        assert c.bot.send_audio_packet(b'after', encode=False) is True
        await wait(lambda: len(c.rules.audio) == 4 or c.rules.violations)
        assert c.rules.audio == [b'hello'] * 3 + [b'after']
        assert c.rules.nonces[-1] == (4).to_bytes(4, 'big')


def test_source_binding():
    old, new = (HOST, 5555), (HOST, 7777)
    request = DISCOVERY.pack(1, 70, 1, b'', 0)
    r = session(ssrc=1, legacy=True, peer_version=0)
    for source in [old, new, new]:
        for addr in [old, new]:
            assert r.udp(request, addr) == [DISCOVERY.pack(2, 70, 1, HOST.encode(), addr[1])]
            assert r.source is None
        assert r.receive(select(port=source[1]))[0].op == 4
        assert r.udp(request, old) and r.source == source
        assert speak(r, 5) == [] and r.speaking == [5]
        assert r.udp(audio(MODE, nonce=8), source) == []
        r.close(4006)
        r.open()
        r.receive(login(r.place))
    assert not r.violations


def test_nonce():
    addr = (HOST, 5555)
    r = session(ssrc=1, legacy=True, peer_version=0)
    for nonce in [8, 1]:
        assert r.receive(select())[0].op == 4
        assert speak(r, 0) == []
        assert r.udp(audio(MODE, nonce=nonce), addr) == []
        assert r.receive(Frame(15, {'any': 0}).wire()) == []
        r.close(4006)
        r.open()
        r.receive(login(r.place))
        assert r.wanted(1)
    r.receive(select())
    speak(r)
    assert r.udp(audio(MODE, nonce=1), addr) == []
    r.close(4015)
    r.open()
    assert r.udp(audio(MODE, nonce=2), addr) == [] and len(r.dropped) == 1
    assert r.receive(login(r.place, 7)) == [Frame(9, None)]
    assert r.udp(audio(MODE, nonce=3), addr) == []
    assert r.udp(audio(MODE, nonce=4), (HOST, 7777)) == []
    assert r.udp(audio(MODE, nonce=5), addr) == []
    assert r.udp(audio(MODE, nonce=7), addr) == []
    assert r.udp(audio(MODE, nonce=7), addr) == [Close(4020)]
    r.open()
    assert r.receive(login(r.place, 7)) == [Frame(9, None)]
    assert r.udp(audio(MODE, nonce=5), addr) == [Close(4020)]


def test_deadline_reset():
    now = [0]
    r = session(now=lambda: now[0], heartbeat_timeout=1)
    now[0] = 2
    r.open()
    assert r.tick() == []
    assert r.receive(login(r.place, 7, seq_ack=1)) == [Close(4006)]
    assert r.violations == ['4006 invalid resume sequence']


def test_group_ownership():
    r = session()
    r.receive(select())
    old = Group(r)
    r.open()
    r.receive(login(r.place))
    r.receive(select())
    with pytest.raises(ValueError, match='replaced group'):
        old.start()
    assert r.buffer.sent == 0 and not r.buffer.history
    g = Group(r)
    bot = Peer(g.mls, BOT, 100)
    for package in (Peer(g.mls, BOT, 100).key_package, bot.key_package):
        assert r.receive(b'\x1a' + package) == [] and r.package == package
    g.propose(add=g.alice.key_package)
    g.revoke(next(iter(g.additions)))
    assert not g.additions
    g.admit(42)
    assert r.dave.advance(expired=True) == [Frame(22, dict(transition_id=42))]
    assert r.receive(Frame(23, dict(transition_id=42)).wire()) == []
    assert r.receive(Frame(23, dict(transition_id=43)).wire()) == [Close(4020)]


def test_script():
    t = session(legacy=True).dave
    t.script(21, dict(transition_id=3, protocol_version=0))
    t.script(24, dict(epoch=1, protocol_version=1))
    assert t.answer(23, 3) == []
    t.script(21, dict(transition_id=4, protocol_version=1))
    t.script(21, dict(transition_id=5, protocol_version=1))
    for tid in (3, 3, 4, 6):
        assert t.script(22, dict(transition_id=tid)) == Frame(22, dict(transition_id=tid))
        assert t.pending == 5 and t.version == 1
    t.script(22, dict(transition_id=5))
    assert t.pending is None
    with pytest.raises(ValueError):
        t.answer(23, 6)
    with pytest.raises(ValueError):
        t.prepare(65536, 1)
    for reuse in (False, True):
        t.script(30, b'\0\7welcome')
        t.script(22, dict(transition_id=7))
        if reuse:
            t.prepare(7, 1)
        else:
            assert t.answer(31, 7) == []
        with pytest.raises(ValueError):
            t.answer(31, 7)


@pytest.mark.asyncio
async def test_envelope():
    async with VoiceServer(memory=True) as s:
        s.place.join(100)
        ws = s.accept(8)
        await ws.receive()
        await ws.send_str(login(s.place))
        await ws.receive()
        bad = Frame(11, {'user_ids': None})
        bad.data['user_ids'] = ['10']
        for f in [
            bad,
            Frame(11, {'user_ids': []}),
            Frame(25, b'x'),
            Frame(6, 12),
            Frame(9, None, 1),
            Frame(13, {'user_id': '10'}, -99),
            Frame(13, {'user_id': '10'}, 65536),
        ]:
            with pytest.raises(ValueError):
                ws.push([f])
        with pytest.raises(NotImplementedError, match='not modelled'):
            ws.push([Frame(15, {'any': 0})])
        assert ws.outbox.empty()
        for f in (s.rules.send(6, dict(t=12)), s.rules.send(9, None)):
            assert f.seq is None
        assert s.rules.buffer.sent == 0
        f = s.rules.send(11, dict(user_ids=['10']))
        ws.push([f])
        original = (await ws.receive()).data
        f.data.clear()
        ws.end(4015)
        ws = s.accept(8)
        await ws.receive()
        s.gates['handshake'].clear()
        await ws.send_str(login(s.place, 7))
        s.gates['handshake'].set()
        assert (await ws.receive()).data == Frame(9, None).wire()
        assert (await ws.receive()).data == original
        assert ws.sent[-1].data == {'user_ids': ['10']}


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
async def test_processor_failure(memory):
    with pytest.raises(AssertionError, match='processor failed'):
        async with VoiceServer(memory=memory) as s:
            s.place.join(100)
            ws = await s.connect('wss://' + s.endpoint + '/?v=8')
            await ws.receive()

            def fail(raw):
                raise RuntimeError('processor failed')

            s.rules.receive = fail
            s.gates['handshake'].clear()
            await ws.send_str(login(s.place))
            await wait(lambda: s.link.pending)
            s.gates['handshake'].set()
            assert (await asyncio.wait_for(ws.receive(), 5)).data == 1011
            await ws.close()


@pytest.mark.asyncio
async def test_handler_failure():
    with pytest.raises(AssertionError, match='handler failed'):
        async with VoiceServer() as s:

            def fail(version):
                raise RuntimeError('handler failed')

            s.accept = fail
            ws = await s.connect('wss://' + s.endpoint + '/?v=8')
            await asyncio.wait_for(ws.receive(), 5)
            await ws.close()


@pytest.mark.asyncio
async def test_detached_tick():
    for resume in (False, True):
        async with VoiceServer(memory=True, transition_timeout=0, legacy=True) as s:
            s.place.join(100)
            w = s.accept(8)
            await w.send_str(login(s.place))
            await w.send_str(select())
            r = s.rules
            w.push(r.emit([r.dave.prepare(5, 0)]))
            w.end(4015)
            assert r.tick() == [] and r.dave.version == 0 and r.buffer.sent == 2
            w = s.accept(8)
            await w.receive()
            w.push(r.tick())
            assert w.outbox.empty()
            with pytest.raises(ValueError, match='unauthenticated'):
                w.push([Frame(22, dict(transition_id=5))])
            if resume:
                await w.send_str(login(s.place, 7, seq_ack=1))
                assert (await w.receive()).data == Frame(9, None).wire()
                assert (await w.receive()).data == Frame(22, dict(transition_id=5), 2).wire()
            else:
                await w.send_str(login(s.place))
                assert json.loads((await w.receive()).data)['op'] == 2 and r.buffer.sent == 0
            assert w.outbox.empty()


@pytest.mark.asyncio
async def test_socket_gates():
    async with VoiceServer(memory=True) as s:
        s.place.join(100)
        url = 'wss://' + s.endpoint + '/?v=8'
        for invalid in (url.replace('wss', 'ws'), url.replace(s.endpoint, 'wrong')):
            with pytest.raises(ConnectionResetError):
                await s.connect(invalid)
            s.expected.append('wrong endpoint')
        s.gates['open'].clear()
        opening = asyncio.create_task(s.connect(url))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not opening.done()
        s.gates['open'].set()
        w = await opening
        await w.receive()
        s.place.join(101)
        await w.send_str(login(s.place))
        assert (await w.receive()).data == 4006
        with pytest.raises(ConnectionResetError):
            await s.connect(url)  # The name before the move
        s.expected.append('wrong endpoint')
        assert s.endpoint == s.place.endpoint and s.endpoint not in url
        w = await s.connect('wss://' + s.endpoint + '/?v=8')
        s.gates['handshake'].clear()
        await w.send_str(login(s.place))
        assert s.link.pending
        s.gates['close'].clear()
        closing = asyncio.create_task(w.close())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert s.link.ended.is_set() and not s.link.pending and not closing.done()
        s.gates['close'].set()
        await closing


@pytest.mark.asyncio
async def test_say_requires_current_transport():
    async with Call(memory=True) as c:
        link = await c.join()
        c.place.allocate(c.place.endpoint)  # Unlike a move, this doesn't end the old link.
        assert link.authenticated
        with pytest.raises(ValueError):
            c.say(b'old')
        link.end(4015)
        with pytest.raises(ValueError):
            c.say(b'detached')


@pytest.mark.asyncio
async def test_discovery_order():
    async with VoiceServer(memory=True, ssrc=1) as s:
        s.gates['udp'].clear()
        request = DISCOVERY.pack(1, 70, 1, b'', 0)
        for port in (5001, 5002):
            s.datagram_received(request, (HOST, port))
        assert s.asked.is_set() and s.incoming.empty()
        for port in (5001, 5002):
            s.answer()
            assert DISCOVERY.unpack(s.incoming.get_nowait())[-1] == port
        assert not s.delayed


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
async def test_refused_websocket(memory):
    async with VoiceServer(memory=memory) as s:
        s.place.join(100)
        s.refuse.extend([503, 0] if memory else [503, 0, 0])  # aiohttp repeats a GET once if the server hangs up
        url = 'wss://' + s.endpoint + '/?v=8'
        with pytest.raises(aiohttp.WSServerHandshakeError) as error:
            await s.connect(url)
        assert error.value.status == 503
        with pytest.raises((ConnectionResetError, aiohttp.ClientConnectionError)):
            await s.connect(url)
        assert not s.links and not s.refuse
        ws = await s.connect(url)
        assert json.loads((await ws.receive()).data)['op'] == 8
        await ws.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
async def test_link_seen(memory):
    async with Call(memory=memory) as c:
        link = await c.join()
        for number in range(1, 20):
            link.push([c.rules.send(11, dict(user_ids=[str(number)]))])
            await asyncio.wait_for(link.seen(), 5)
            assert c.state.ws.seq_ack == number
        link.push([c.rules.send(11, dict(user_ids=['30']))])
        link.end(4015)
        await asyncio.wait_for(link.seen(), 5)

    async with VoiceServer(memory=memory) as s:
        s.place.join(100)
        ws = await s.connect('wss://' + s.endpoint + '/?v=8')
        waiting = asyncio.ensure_future(s.links[-1].seen())
        assert not (await asyncio.wait({waiting}, timeout=0.05))[0]
        assert json.loads((await ws.receive()).data)['op'] == 8
        if memory:  # The bot has taken everything, but hasn't come back for more.
            assert not (await asyncio.wait({waiting}, timeout=0.05))[0]
        reading = asyncio.ensure_future(ws.receive())
        await asyncio.wait_for(waiting, 5)
        assert not reading.done()
        reading.cancel()
        await ws.close()


SPEAK = Frame(5, dict(ssrc=1, delay=0, speaking=1)).wire()
MISSPEAK = Frame(5, dict(ssrc=2, delay=0, speaking=1)).wire()
BLAME = {None: '4020 audio before speaking', MISSPEAK: '4020 audio after speaking with another SSRC'}


@contextlib.asynccontextmanager
async def transport(server):
    """A bot without a library that has selected its protocol. Gives its websocket, and a function that sends audio."""
    server.place.join(100)
    ws = await server.connect('wss://' + server.endpoint + '/?v=8')
    await ws.receive()
    await ws.send_str(login(server.place))
    await ws.receive()
    nonces = iter(range(1, 100))
    if server.memory:
        await ws.send_str(select())
        await ws.receive()
        yield ws, lambda: server.datagram_received(audio(MODE, nonce=next(nonces)), (HOST, 5555))
        await ws.close()
        return
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        udp.bind((HOST, 0))
        udp.connect((HOST, server.rules.port))
        udp.send(DISCOVERY.pack(1, 70, 1, b'', 0))
        await wait(server.asked.is_set)
        await ws.send_str(select(port=udp.getsockname()[1]))
        await ws.receive()
        yield ws, lambda: udp.send(audio(MODE, nonce=next(nonces)))
    await ws.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('before', [None, MISSPEAK])
async def test_audio_overtakes_speaking(before):
    """The bot sent SPEAKING first. The server gets the audio first, because UDP and TCP have no common order."""
    async with VoiceServer(legacy=True, peer_version=0) as s, transport(s) as (ws, send):
        link, held = s.link, []
        if before:
            await ws.send_str(before)
            await wait(lambda: s.rules.announced == [2])
        process, link.process = link.process, held.append  # SPEAKING is still on its way
        await ws.send_str(SPEAK)
        send()
        send()
        await wait(lambda: len(link.early) == 2 and held)
        assert not s.rules.audio and not s.place.violations
        reading = asyncio.ensure_future(ws.receive())
        link.process = process
        process(held[0])
        assert s.rules.audio == [b'hello'] * 2 and s.rules.announced[-1] == 1
        await wait(lambda: not s.judging)
        assert s.link.authenticated and not s.place.violations and not s.rules.dropped
        reading.cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize('late', [False, True])
@pytest.mark.parametrize('before', [None, MISSPEAK])
async def test_audio_without_speaking(late, before):
    """A bot that never sends SPEAKING with its SSRC, or sends it after its audio."""
    async with VoiceServer(legacy=True, peer_version=0) as s, transport(s) as (ws, send):
        s.expected.append(BLAME[before])
        if before:
            await ws.send_str(before)
            await wait(lambda: s.rules.announced)
        send()
        reading = asyncio.ensure_future(ws.receive())
        await wait(lambda: s.place.violations)
        if late:
            with contextlib.suppress(ConnectionError):  # The bot may know of the close by now.
                await ws.send_str(SPEAK)
        msg = await asyncio.wait_for(reading, 5)
        assert msg.type == aiohttp.WSMsgType.CLOSE and msg.data == 4020
        assert not s.rules.audio and not s.rules.dropped
        assert audio(MODE, nonce=1) in s.rules.datagrams


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
@pytest.mark.parametrize('before', [None, MISSPEAK])
async def test_audio_without_speaking_until_the_end(memory, before):
    """The bot doesn't read, so that it never answers a ping. It leaves without SPEAKING."""
    async with VoiceServer(memory=memory, legacy=True, peer_version=0) as s:
        s.expected.append(BLAME[before])
        async with transport(s) as (ws, send):
            if before:
                await ws.send_str(before)
                await wait(lambda: s.rules.announced)
            send()
            await wait(lambda: s.link.early)
            assert not s.place.violations
        await wait(lambda: s.place.violations)

    # If the server ends the connection, SPEAKING may have been on its way.
    async with VoiceServer(memory=memory, legacy=True, peer_version=0) as s, transport(s) as (_, send):
        send()
        await wait(lambda: s.link.early)
        s.link.end(4015)
        await wait(lambda: s.rules.dropped)
        assert s.rules.datagrams[-1] == audio(MODE, nonce=1)
        await wait(lambda: not s.judging)


@pytest.mark.asyncio
async def test_connection_breaks_before_speaking():
    """Without a close frame, SPEAKING may be lost. So nobody knows if the bot made a mistake."""
    async with VoiceServer(legacy=True, peer_version=0) as s, transport(s) as (_, send):
        send()
        await wait(lambda: s.link.early)
        await s.session.close()  # This closes only the TCP connection.
        await wait(lambda: s.rules.dropped)


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
async def test_server_stops_before_speaking(memory):
    """The bot stays connected to the end. If it never sent SPEAKING, that is found although it doesn't read."""
    s = VoiceServer(memory=memory, legacy=True, peer_version=0)
    s.expected.append(BLAME[None])
    async with s:
        async with contextlib.AsyncExitStack() as stack:
            _, send = await stack.enter_async_context(transport(s))
            send()
            await wait(lambda: s.link.early)
            left = stack.pop_all()
    await left.aclose()


@pytest.mark.asyncio
async def test_server_stops_while_speaking_arrives():
    async with VoiceServer(legacy=True, peer_version=0) as s:
        async with contextlib.AsyncExitStack() as stack:
            ws, send = await stack.enter_async_context(transport(s))
            link = s.link
            process, link.process = link.process, lambda raw: loop.call_later(0.05, process, raw)
            loop = asyncio.get_running_loop()
            await ws.send_str(SPEAK)
            send()
            await wait(lambda: link.early)
            left = stack.pop_all()
    assert s.rules.audio == [b'hello']
    await left.aclose()


@pytest.mark.asyncio
async def test_discovery_before_speaking():
    """A bot can repeat its request after it has selected the protocol. That isn't audio."""
    async with VoiceServer(memory=True, legacy=True, peer_version=0) as s, transport(s):
        s.datagram_received(DISCOVERY.pack(1, 70, 1, b'', 0), (HOST, 5555))
        assert DISCOVERY.unpack(s.incoming.get_nowait())[-1] == 5555


@pytest.mark.asyncio
async def test_judge_error():
    error = RuntimeError('no judgement')
    s = VoiceServer(memory=True, legacy=True, peer_version=0)
    with pytest.raises(AssertionError, match='no judgement'):
        async with s, transport(s) as (ws, send):
            with patch.object(s.link, 'seen', side_effect=error):
                send()
                await wait(lambda: s.errors)
            await ws.send_str(SPEAK)
    assert s.errors == [error]


def test_dropped_session():
    """Voice Close Event Codes, 4014: 'the main gateway session was dropped'."""
    place = Placement(guild=1)
    gw = Gateway(lambda: 0, [payloads.guild(1), payloads.guild(2)], bot_id=BOT, voice=[place])

    def connect(op, **data):
        c = gw.connect()
        data = dict(dict(token='test', intents=129, properties=dict(os='', browser='', device='')), **data)
        c.receive(json.dumps(dict(op=op, d=data)))
        return c

    def ask(c, channel, guild=1):
        c.out.clear()
        data = dict(guild_id=guild, channel_id=channel, self_mute=False, self_deaf=False)
        c.receive(json.dumps(dict(op=4, d=data)))
        return [event['t'] for event in c.out]

    def states(c):
        return [event['d']['voice_states'] for event in c.out if event['t'] == 'GUILD_CREATE' and event['d']['id'] == '1']

    first = connect(2)
    assert states(first) == [[]]
    assert ask(first, 100) == ['VOICE_STATE_UPDATE', 'VOICE_SERVER_UPDATE']
    assert ask(first, 100, guild=2) == []

    # The connection can break without an end of the session, and of the call.
    first.close(4000, client=True)
    seq = len(gw.sessions['1'].events)
    first = connect(6, session_id='1', seq=seq)
    assert place.channel == '100' and first.session

    # Discord may still have the old session when the bot starts another one.
    gw.now = lambda: 5
    second = connect(2)
    ((state,),) = states(second)
    assert (state['user_id'], state['channel_id'], state['session_id']) == (str(BOT), '100', place.session)
    assert 'guild_id' not in state

    # Only the session that joined can leave.
    assert place.session == '1'
    first.out.clear()
    assert ask(second, None) == [] and not first.out and place.channel == '100'

    # Measured: a join by another session brings a voice server, also in the same channel. Not measured: the call then
    # belongs to the session that asked last.
    assert ask(second, 100) == ['VOICE_STATE_UPDATE', 'VOICE_SERVER_UPDATE'] and place.session == '2'
    assert ask(second, 100) == ['VOICE_STATE_UPDATE']
    assert ask(first, 100) == ['VOICE_STATE_UPDATE', 'VOICE_SERVER_UPDATE'] and place.session == '1'
    first.out.clear()
    assert ask(second, 101) == ['VOICE_STATE_UPDATE', 'VOICE_SERVER_UPDATE']
    assert place.session == '2' and [event['t'] for event in first.out] == ['VOICE_STATE_UPDATE', 'VOICE_SERVER_UPDATE']
    assert ask(first, None) == [] and place.channel == '101'

    # A close with 1000 ends the session. The other one hears of it. A close with 4000 changes nothing.
    second.close(1000, client=True)
    ((name, state),) = [(event['t'], event['d']) for event in first.out]
    assert name == 'VOICE_STATE_UPDATE' and state['channel_id'] is place.channel is None and state['session_id'] == '2'
    assert ask(first, 100) and place.session == '1'
    gw.now = lambda: 10
    third = connect(2)
    third.out.clear()
    first.close(4000, client=True)
    assert place.channel == '100' and not third.out
    gw.sessions['1'].expire()
    assert [event['d']['channel_id'] for event in third.out] == [None]
    gw.now = lambda: 15
    assert states(connect(2)) == [[]]
    gw.check()


@pytest.mark.asyncio
async def test_voice_before_ready():
    """Measured: Discord ignores a join between IDENTIFY and READY. After RESUME it takes one."""
    place = Placement(guild=1)
    gw = Gateway(lambda: 0, [payloads.guild(1)], bot_id=BOT, voice=[place])
    server = Server(
        gw, Plan(hold={'READY', 'GUILD_CREATE'}), Plan(hold={'RESUMED', 'VOICE_STATE_UPDATE', 'VOICE_SERVER_UPDATE'})
    )

    async def log_in(op, **data):
        ws = await server.memory(gw.url + '?v=10')
        await ws.receive()
        await ws.send_str(json.dumps(dict(op=op, d=dict(data, token='test'))))
        return ws, server.wires[-1]

    async def join(ws):
        await ws.send_str(json.dumps(dict(op=4, d=dict(guild_id=1, channel_id=100, self_mute=False, self_deaf=False))))

    ws, wire = await log_in(2, intents=129, properties=dict(os='', browser='', device=''))
    await join(ws)
    assert place.channel is None and wire.conn.open and [event['t'] for event in wire.held] == ['READY', 'GUILD_CREATE']
    await wire.release()
    await ws.receive()
    await join(ws)
    assert place.channel == '100' and wire.conn.open

    await wire.abort()
    place.drop()
    ws, wire = await log_in(6, session_id='1', seq=1)
    await join(ws)
    assert place.channel == '100'
    assert [event['t'] for event in wire.held][-3:] == ['RESUMED', 'VOICE_STATE_UPDATE', 'VOICE_SERVER_UPDATE']
    gw.check()


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
async def test_other_sessions_hear_of_a_call(memory):
    """Their events are sent at once, without a flush by the test."""
    now = [0.0]
    place = Placement(guild=1)
    gw = Gateway(lambda: now[0], [payloads.guild(1)], bot_id=BOT, voice=[place])
    server = Server(gw)

    async def heard(ws):
        data = json.loads((await asyncio.wait_for(ws.receive(), 5)).data)
        return (data['d']['channel_id'], data['d']['session_id']) if data['t'] == 'VOICE_STATE_UPDATE' else data['t']

    async with contextlib.AsyncExitStack() as stack:
        http = await stack.enter_async_context(aiohttp.ClientSession())
        if not memory:
            await stack.enter_async_context(server)
        sockets = []
        for _ in range(2):
            url = gw.url + '?v=10'
            ws = await (server.memory(url) if memory else http.ws_connect(url))
            await ws.receive()
            data = dict(token='test', intents=129, properties=dict(os='', browser='', device=''))
            await ws.send_str(json.dumps(dict(op=2, d=data)))
            assert [await heard(ws), await heard(ws)] == ['READY', 'GUILD_CREATE']
            sockets.append(ws)
            now[0] += 5
        joining, other = sockets
        data = dict(guild_id='1', channel_id='100', self_mute=False, self_deaf=False)
        await joining.send_str(json.dumps(dict(op=4, d=data)))
        assert await heard(other) == ('100', '1')
        assert await heard(other) == 'VOICE_SERVER_UPDATE'
        await joining.close(code=1000)
        assert await heard(other) == (None, '1')
        await other.close()
        await server.cleanup()


@contextlib.asynccontextmanager
async def both_gateways(now=lambda: 0.0):
    """A real client with the websocket of the main gateway, and those and the UDP socket of a voice server."""

    class Bot(discord.Client):
        async def before_identify_hook(self, shard_id, *, initial=False):
            pass

    guild = payloads.guild(
        1,
        channels=[payloads.channel(100, type=2, bitrate=64000, user_limit=0)],
        members=[payloads.member(BOT, user=payloads.user(BOT, bot=True))],
        member_count=1,
    )
    place = Placement(guild=1)
    gw = Gateway(now, [guild], bot_id=BOT, voice=[place])
    bot = Bot(intents=discord.Intents(guilds=True, voice_states=True), guild_ready_timeout=0)
    async with VoiceServer(place=place) as voice, Server(gw) as server:
        async with server.running(bot, voice=[voice]):
            await asyncio.wait_for(wait(bot.is_ready), 10)
            channel = bot.get_channel(100)
            assert isinstance(channel, discord.VoiceChannel)
            client = await channel.connect(reconnect=False, timeout=20)
            assert client.is_connected() and voice.rules.chosen['address'] == HOST and place.channel == '100'
            assert client.session_id == place.session == bot.ws.session_id
            yield server, voice, client


@pytest.mark.asyncio
async def test_session_with_a_call_ends():
    now = [0.0]
    async with both_gateways(lambda: now[0]) as (server, voice, client):
        link = voice.link
        now[0] = 5
        server.gateway.connections[0].signal(9, False)
        await server.flush()
        await asyncio.wait_for(wait(lambda: link.close_code == 4014), 10)
        assert voice.place.channel is None
        # The client can't tell this from a move, and would wait for another server.
        await client.disconnect(force=True)


@pytest.mark.asyncio
async def test_rejoin_under_a_new_name():
    async with both_gateways() as (server, voice, client):
        first = voice.endpoint
        await client.disconnect()
        client = await client.channel.connect(reconnect=False, timeout=20)
        assert client.is_connected() and len(voice.links) == 2
        assert voice.endpoint == voice.place.endpoint == f'voice{voice.place.generation}.{first}'
        assert client.session_id == next(iter(server.gateway.sessions))


@pytest.mark.asyncio
async def test_name_of_another_server():
    place = Placement()
    async with VoiceServer(place=place) as first, VoiceServer(place=place) as second:
        place.join(100)
        place.allocate(second.host)
        with pytest.raises(ConnectionResetError):
            await first.connect(f'wss://{place.endpoint}/?v=8')
        first.expected.append('wrong endpoint')
        second.expected.append('wrong endpoint')
        await (await second.connect(f'wss://{place.endpoint}/?v=8')).close()


@pytest.mark.asyncio
@pytest.mark.parametrize('paused', [False, True])
async def test_client_closes_during_a_call(caplog, paused):
    caplog.set_level('DEBUG', 'discord.voice_state')
    async with both_gateways() as (server, voice, _):
        if paused:
            server.wires[-1].pause()
    assert voice.place.channel is None
    assert 'Timed out waiting for voice disconnection confirmation' not in caplog.messages
