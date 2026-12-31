"""Protocol on both transports, including discord.py as the peer."""

from __future__ import annotations

import asyncio
import json
import math
import os
import sys
import threading
import time
import zlib
from typing import Any

import aiohttp
import pytest
from hypothesis import given, settings, strategies as st

import discord
from discord.gateway import DiscordWebSocket, KeepAliveHandler
from fakes import payloads as p
from fakes.clock import fake_clock, run, until
from fakes.gateway import Gateway, Plan, Policy, PRIVILEGED, Server
from fakes.http import Limits, Rest, memory as http_memory, server as http_server

LONG = os.getenv('GATEWAY_LONG') == '1'
WIRE = settings(max_examples=150 if LONG else 8, deadline=None, derandomize=True)
CLIENT = settings(max_examples=50 if LONG else 4, deadline=None, derandomize=True)
METHODS = [None, 'zlib-stream']
if sys.version_info >= (3, 14) or discord.utils._ActiveDecompressionContext.COMPRESSION_TYPE == 'zstd-stream':
    METHODS.append('zstd-stream')


def identify(**kwargs):
    data = dict(token='test', intents=0, properties=dict(os='os', browser='b', device='d'))
    data.update(kwargs)
    return json.dumps(dict(op=2, d=data))


async def message(socket):
    msg = await socket.receive(timeout=5)
    assert msg.type in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY), msg
    return msg.data


@pytest.mark.asyncio
async def test_plans():
    gw = Gateway(asyncio.get_running_loop().time, [p.guild(1)])
    plan = Plan(hold={'READY', 'GUILD_CREATE'}, lose={11})
    async with Server(gw, Plan(refuse=503), Plan(refuse=0), plan, Plan(first=7)) as server:
        async with aiohttp.ClientSession() as http:
            with pytest.raises(aiohttp.WSServerHandshakeError) as error:
                await http.ws_connect(gw.url)
            assert error.value.status == 503
        with pytest.raises(ConnectionResetError):
            await server.memory()
        wire = await server.memory()
        assert json.loads(await message(wire))['op'] == 10
        await wire.send_str(identify(intents=1))
        await wire.send_str('{"op":1,"d":null}')
        assert wire.messages.empty() and len(wire.held) == 2
        await wire.release(1)
        await wire.release()
        assert [json.loads(await message(wire))['s'] for _ in range(2)] == [2, 1]
        plan.blackhole = True
        await wire.send_str('lost')
        plan.broken = True
        with pytest.raises(ConnectionResetError):
            await wire.send_str('broken')
        await wire.abort()
        assert wire.close_code == 1006 and wire.conn.data(1) == [None]
        async with aiohttp.ClientSession() as http:
            async with http.ws_connect(gw.resume_url) as sock:
                assert json.loads(await message(sock))['op'] == 7
        assert len(server.history) == 4


@pytest.mark.asyncio
async def test_silent():
    gw = Gateway(asyncio.get_running_loop().time, interval=30, timeout=0.03)
    async with Server(gw):
        async with aiohttp.ClientSession() as http:
            async with http.ws_connect(gw.url) as socket:
                assert json.loads(await message(socket))['op'] == 10
                assert (await socket.receive(timeout=5)).data == 1000
        gw.check('heartbeat timeout')


@pytest.mark.asyncio
async def test_cleanup():
    with pytest.raises(AssertionError, match='decode'):
        async with Server(Gateway(lambda: 0)) as server:
            wire = await server.memory()
            await wire.send_str('bad')


@pytest.mark.asyncio
async def test_compressed_packets():
    """Without `compress=` in the address, `compress: true` in IDENTIFY compresses READY and GUILD_CREATE, each by itself."""
    guild = p.guild(1, channels=[p.channel(10)])
    big = p.message(30, channel_id='10', guild_id='1', content='x' * 2000)
    for address in ('', '?v=10&encoding=json'):
        for compress in (True, False):
            for memory in (True, False):
                gw = Gateway(asyncio.get_running_loop().time, [guild], privileged=PRIVILEGED)
                async with Server(gw) as server, aiohttp.ClientSession() as http:
                    url = gw.url.partition('?')[0] + address
                    socket = await (server.memory(url) if memory else http.ws_connect(url))
                    await socket.send_str(identify(intents=1 | 1 << 9 | 1 << 15, compress=compress))
                    await socket.send_str('{"op":1,"d":null}')
                    await socket.send_str('{"op":8,"d":{"guild_id":"1","query":"zzz","limit":1}}')
                    await asyncio.wait_for(until(lambda: 8 in [m['op'] for m in gw.connections[0].received]), 5)
                    gw.dispatch('MESSAGE_CREATE', big)
                    await server.flush()
                    kinds = {}
                    for _ in range(6):
                        raw = await message(socket)
                        data = json.loads(zlib.decompress(raw) if isinstance(raw, bytes) else raw)
                        kinds[data['t'] or data['op']] = type(raw)
                    packed = bytes if compress else str
                    assert kinds == {
                        **{10: str, 'READY': packed, 'GUILD_CREATE': packed, 11: str},
                        **{'GUILD_MEMBERS_CHUNK': str, 'MESSAGE_CREATE': str},
                    }
                    await socket.close()


@WIRE
@given(st.sampled_from(METHODS), st.lists(st.text(max_size=100), min_size=1, max_size=12), st.integers(1, 10**10))
def test_same_wire(method, names, uid):
    async def exercise():
        gw = Gateway(asyncio.get_running_loop().time)
        memory = Gateway(gw.now)
        local = Server(memory)
        async with Server(gw) as server, aiohttp.ClientSession() as http:
            memory.url, memory.resume_url = gw.url, gw.resume_url
            url = gw.url + '?encoding=json&v=10' + ('&compress=' + method if method else '')
            decoder: Any = None
            a = await local.memory(url)
            async with http.ws_connect(url) as b:
                if method == 'zlib-stream':
                    decoder = zlib.decompressobj()
                elif method == 'zstd-stream':
                    decoder = getattr(discord.utils._ActiveDecompressionContext(), 'decompressor')

                async def compare():
                    raw = await message(a)
                    assert raw == await message(b)
                    if method == 'zlib-stream':
                        assert raw.endswith(b'\x00\x00\xff\xff')
                    if method:
                        raw = decoder.decompress(raw)
                    elif isinstance(raw, bytes):
                        raw = zlib.decompress(raw)
                    result = json.loads(raw)
                    if method:
                        assert not decoder.eof
                    return result

                assert (await compare())['op'] == 10
                for ws in (a, b):
                    await ws.send_str(identify(compress=True))
                assert (await compare())['t'] == 'READY'
                for seq, name in enumerate(names, 2):
                    for peer in (server, local):
                        peer.gateway.dispatch('USER_UPDATE', p.user(uid, username=name))
                        await peer.flush()
                    reply = await compare()
                    assert reply['s'] == seq and reply['d']['username'] == name
                for ws in (a, b):
                    await ws.send_str(json.dumps(dict(op=1, d=len(names) + 1)))
                assert (await compare())['op'] == 11
            await local.cleanup()

    asyncio.run(exercise())


async def client_case(sharded, memory, uid, name):
    gw = Gateway(asyncio.get_running_loop().time, bot_id=uid)
    kwargs: dict[str, Any] = {'shard_count': 1} if sharded else {}
    cls = discord.AutoShardedClient if sharded else discord.Client
    client = cls(intents=discord.Intents.none(), guild_ready_timeout=0, **kwargs)

    async with Server(gw) as server:
        async with server.running(client, memory=memory, reconnect=False) as task:
            await asyncio.wait_for(until(lambda: client.is_ready() or task.done()), 10)
            if task.done():
                task.result()
            assert client.user and client.user.id == uid
            assert gw.connections[0].session
            assert [m['op'] for m in gw.connections[0].received[:2]] == [1, 2]
            gw.connections[0].signal(1)
            await server.flush()
            await asyncio.wait_for(until(lambda: len(gw.connections[0].data(1)) == 2), 5)
            gw.dispatch('USER_UPDATE', p.user(uid, username=name, bot=True))
            await server.flush()
            await asyncio.wait_for(until(lambda: client.user and client.user.name == name), 5)


@pytest.mark.parametrize('sharded', [False, True])
@pytest.mark.parametrize('memory', [False, True])
@CLIENT
@given(st.integers(1, 2**60), st.text(alphabet='abcdefghij', min_size=2, max_size=20))
def test_real_client(sharded, memory, uid, name):
    asyncio.run(client_case(sharded, memory, uid, name))


@pytest.mark.asyncio
@pytest.mark.parametrize('interval', [20, 50])
@pytest.mark.parametrize('memory', [True, False])
@pytest.mark.parametrize('cls', [discord.Client, discord.AutoShardedClient])
async def test_short_interval(cls, memory, interval):
    # On a busy computer the event loop can stand still for more than a second. This isn't about the deadline.
    gw = Gateway(asyncio.get_running_loop().time, interval=interval, timeout=math.inf)
    client = cls(intents=discord.Intents.none(), guild_ready_timeout=0)
    async with Server(gw) as server:
        async with server.running(client, memory=memory, reconnect=False):
            await asyncio.wait_for(until(client.is_ready), 10)
            first = gw.connections[0]
            await asyncio.wait_for(until(lambda: len(first.data(1)) >= 4), 5)
            assert first.open and len(gw.connections) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('code', [4007, 4009])
@pytest.mark.xfail(
    strict=True, raises=AssertionError, reason='DiscordWebSocket.poll_event requests RESUME after a new session is required'
)
async def test_new_session(code):
    from discord.gateway import ReconnectWebSocket

    gw = Gateway(asyncio.get_running_loop().time)
    server = Server(gw)
    wire: Any = await server.memory()
    await message(wire)
    await wire.send_str(identify())
    await message(wire)
    ws = DiscordWebSocket(wire, loop=asyncio.get_running_loop())
    ws.shard_id = None
    ws._max_heartbeat_timeout = 5
    wire.conn.close(code)
    await server.flush()
    with pytest.raises(ReconnectWebSocket) as exc:
        await ws.poll_event()
    await server.cleanup()
    assert not exc.value.resume


@pytest.mark.asyncio
async def test_change_presence_since():
    gw = Gateway(lambda: 0)
    server = Server(gw)
    wire: Any = await server.memory()
    await wire.send_str(identify())
    ws = DiscordWebSocket(wire, loop=asyncio.get_running_loop())
    ws.shard_id = None
    await ws.change_presence(status='online')
    data = wire.conn.data(3)[0]
    await server.cleanup(check=False)
    assert not gw.violations, data
    assert wire.conn.session.presence == data


@pytest.mark.asyncio
async def test_delivered_cursor():
    gw = Gateway(lambda: 0, [p.guild(1)])
    async with Server(gw, Plan(hold={'GUILD_CREATE'}, lose={'USER_UPDATE'})) as server:
        wire = await server.memory()
        await wire.send_str(identify(intents=1))
        await message(wire)
        await message(wire)
        gw.dispatch('USER_UPDATE', p.user(3))
        await server.flush()
        await wire.send_str('{"op":1,"d":1}')
        await wire.release()
        await message(wire)  # ACK
        await message(wire)
        await wire.send_str('{"op":1,"d":2}')
        gw.check()
        await wire.abort()
        r = await server.memory(gw.resume_url)
        await r.send_str('{"op":1,"d":3}')
        gw.check()
        await r.send_str('{"op":1,"d":2}')
        await r.send_str('{"op":6,"d":{"token":"test","seq":2,"session_id":"1"}}')
        assert r.conn.sent == {2}
        for _ in range(5):
            await message(r)
        assert r.conn.sent == {2, 3, 4}
        await r.send_str('{"op":1,"d":2}')
        gw.check()


@pytest.mark.asyncio
async def test_blocked():
    gate = asyncio.Event()
    server = Server(Gateway(lambda: 0), Plan(hold={'READY'}, close_gate=gate))
    wire = await server.memory()
    await message(wire)
    await wire.send_str(identify())
    readers = [asyncio.create_task(wire.receive()) for _ in range(3)]
    closing = asyncio.create_task(wire.close())
    await asyncio.sleep(0)
    await server.cleanup()
    await server.cleanup()
    await wire.release()
    await wire.flush()
    await asyncio.wait_for(closing, 5)
    for reader in readers:
        assert (await asyncio.wait_for(reader, 5)).type == aiohttp.WSMsgType.CLOSED
    assert gate.is_set() and (await wire.receive()).type == aiohttp.WSMsgType.CLOSED


@pytest.mark.asyncio
async def test_cleanup_primary():
    gw = Gateway(lambda: 0)
    gate = asyncio.Event()

    async def exercise():
        client = discord.Client(intents=discord.Intents.none(), guild_ready_timeout=0)
        async with Server(gw, Plan(close_gate=gate)) as server:
            async with server.running(client, memory=True, reconnect=False):
                await until(client.is_ready)
                gw.violations.append('secondary')
                raise RuntimeError('primary')

    with pytest.raises(RuntimeError, match='primary'):
        await asyncio.wait_for(exercise(), 5)
    assert gate.is_set()


@pytest.mark.asyncio
async def test_manual_watchdog():
    now = 0
    gw = Gateway(lambda: now, interval=1000, timeout=1)
    async with Server(gw) as server, aiohttp.ClientSession() as http:
        async with http.ws_connect(gw.url) as ws:
            await message(ws)
            now = 1
            wire = server.wires[0]
            await asyncio.wait_for(server.watch(wire), 5)
            await server.tick()
            assert wire.conn.open
            now = 1.1
            ticking = asyncio.create_task(server.tick())
            assert (await ws.receive(timeout=5)).data == 1000
            await ticking
            gw.check('heartbeat timeout')


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
async def test_faults(memory):
    gw = Gateway(lambda: 0)
    hello, pause = asyncio.Event(), asyncio.Event()
    server = Server(
        gw,
        Plan(first=1006),
        Plan(first=4000, proxy_close=lambda code: code + 1),
        Plan(hello_gate=hello, pause_gate=pause, reset_on=2),
    )
    async with server, aiohttp.ClientSession() as http:

        async def connect():
            return await (server.memory() if memory else http.ws_connect(gw.url))

        lost = await connect()
        frame = await lost.receive(timeout=5)
        assert frame.type == aiohttp.WSMsgType.CLOSED and frame.data is None and lost.close_code == 1006
        await lost.close()
        rewritten = await connect()
        assert (await rewritten.receive(timeout=5)).data == 4001
        await rewritten.close()
        opening = asyncio.create_task(connect())
        await asyncio.wait_for(until(lambda: len(server.wires) == 3), 5)
        assert not server.wires[-1].conn.received
        hello.set()
        ws = await opening
        await message(ws)
        sending = asyncio.create_task(ws.send_str(identify()))
        await asyncio.sleep(0)
        assert not server.wires[-1].conn.received
        pause.set()
        await sending
        assert (await ws.receive(timeout=5)).type == aiohttp.WSMsgType.CLOSED
        assert ws.close_code == 1006
        await ws.close()


@pytest.mark.asyncio
async def test_intercept_failure():
    async def fail(wire):
        raise ConnectionResetError('callback')

    with pytest.raises(ConnectionResetError, match='callback'):
        async with Server(Gateway(lambda: 0), Plan(intercept=fail)) as server, aiohttp.ClientSession() as http:
            async with http.ws_connect(server.gateway.url) as ws:
                await message(ws)
                await ws.send_str(identify())
                await ws.receive(timeout=5)


@pytest.mark.asyncio
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason='AutoShardedClient resumes with a null session and sequence after the replacement fails before HELLO',
)
async def test_shard_retry():
    # A rejected session followed by a replacement that fails before HELLO.
    now = 0
    gw = Gateway(lambda: now)

    class Sharded(discord.AutoShardedClient):
        async def before_identify_hook(self, shard_id, *, initial=False):
            pass

    expected = ['resume fields']

    async def capture(wire):
        if wire.conn.received[-1]['op'] == 2:
            expected.clear()
        if wire.conn.received[-1]['op'] in (2, 6):
            wire.conn.out.clear()

    client = Sharded(intents=discord.Intents.none(), shard_count=1, guild_ready_timeout=0)
    async with Server(gw, Plan(), Plan(first=4000), Plan(intercept=capture)) as server:
        async with server.running(client, memory=True, expected=expected):
            await asyncio.wait_for(until(client.is_ready), 5)
            now = 5
            gw.connections[0].signal(9, False)
            await server.flush()
            await asyncio.wait_for(until(lambda: len(gw.connections) >= 3 and len(gw.connections[2].received) >= 2), 5)
            login = gw.connections[2].received[1]

    assert login['op'] == 2, (login['op'], login['d'].get('session_id'), login['d'].get('seq'))


@pytest.mark.asyncio
async def test_manual_replies():
    gw = Gateway(lambda: 0, [p.guild(1)])
    async with Server(gw, Plan(manual_members=True, manual_guilds=True)) as server:
        wire = await server.memory()
        await wire.send_str(identify(intents=1))
        await wire.send_str('{"op":8,"d":{"guild_id":"1","user_ids":["1"]}}')
        session = wire.conn.session
        assert session and len(session.events) == 1 and wire.conn.data(8)
        gw.available(p.guild(1))
        session.emit('GUILD_MEMBERS_CHUNK', dict(guild_id='1', members=[], chunk_index=0, chunk_count=1))
        await server.flush()
        assert [e['s'] for e in session.events] == [1, 2, 3]


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [False, True])
async def test_parallel(memory):
    gw = Gateway(lambda: 0)
    gate = asyncio.Event()
    async with Server(gw, Plan(hello_gate=gate)) as server, aiohttp.ClientSession() as http:

        def connect():
            return server.memory() if memory else http.ws_connect(gw.url)

        opening = asyncio.ensure_future(connect())
        await asyncio.wait_for(until(lambda: bool(server.wires)), 5)
        b = await connect()
        await message(b)
        await b.send_str(identify())
        await message(b)
        gw.dispatch('USER_UPDATE', p.user(1))
        await asyncio.wait_for(server.flush(), 5)
        assert json.loads(await message(b))['s'] == 2
        gate.set()
        await (await opening).close()
        await b.close()


@pytest.mark.asyncio
async def test_watch_failure():
    gw = Gateway(asyncio.get_running_loop().time, interval=75, timeout=0.075)

    def fail(code):
        raise ConnectionResetError('watchdog proxy')

    with pytest.raises(ConnectionResetError, match='watchdog proxy'):
        async with Server(gw, Plan(proxy_close=fail)) as server, aiohttp.ClientSession() as http:
            async with http.ws_connect(gw.url) as ws:
                await message(ws)
                assert (await ws.receive(timeout=5)).type == aiohttp.WSMsgType.CLOSED
                gw.check('heartbeat timeout')
                assert server.wires[0].closed


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
@pytest.mark.parametrize('sharded', [True, False])
@pytest.mark.parametrize('release', [True, False])
async def test_startup(memory, sharded, release):
    cls = discord.AutoShardedClient if sharded else discord.Client
    client = cls(intents=discord.Intents.none(), guild_ready_timeout=0)
    gate = asyncio.Event()
    before = set(threading.enumerate())

    def handlers():
        return [t for t in threading.enumerate() if t not in before and isinstance(t, KeepAliveHandler)]

    async def exercise():
        async with Server(Gateway(lambda: 0), Plan(hello_gate=gate)) as server:
            async with server.running(client, memory=memory, reconnect=False):
                await until(lambda: bool(server.wires))
                if release:
                    gate.set()
                    await until(lambda: bool(handlers()))
        assert not server.tasks and client.is_closed()

    await asyncio.wait_for(exercise(), 10)
    for t in handlers():
        await asyncio.get_running_loop().run_in_executor(None, t.join, 1)
    assert not handlers()


@pytest.mark.asyncio
async def test_yield_memory():
    server = Server(Gateway(lambda: 0))
    server.hosts['/gw'] = Plan(first=7)
    for _ in range(3):
        event = asyncio.Event()
        asyncio.get_running_loop().call_soon(event.set)
        wire = await server.memory()
        assert event.is_set() and json.loads(await message(wire))['op'] == 7
    await server.cleanup()


@pytest.mark.asyncio
async def test_memory_read():
    gw = Gateway(lambda: 0, [p.guild(1)])
    async with Server(gw) as server:
        w = await server.memory()
        await w.send_str(identify(intents=1))
        await message(w)
        await message(w)
        await w.send_str('{"op":1,"d":1}')
        gw.check()
        await w.send_str('{"op":1,"d":null}')
        gw.check()
        await w.send_str('{"op":1,"d":2}')
        gw.check('heartbeat sequence')
        await w.abort()
        r = await server.memory(gw.resume_url)
        await r.send_str('{"op":6,"d":{"token":"test","session_id":"1","seq":2}}')
        assert r.conn.open
        await message(r)
        assert json.loads(await message(r)) == dict(op=9, d=False, t=None, s=None)
        gw.check('resume sequence')

        # The thread prepared heartbeat 1 before the event loop read event 2.
        w = await server.memory(gw.resume_url)
        await w.send_str('{"op":6,"d":{"token":"test","session_id":"1","seq":1}}')
        await message(w)
        assert json.loads(await message(w))['s'] == 2
        await w.send_str('{"op":1,"d":1}')
        gw.check()


@pytest.mark.asyncio
async def test_plausible():
    gw = Gateway(lambda: 0, [p.guild(1)])
    async with Server(gw, Plan(hold={'USER_UPDATE'})) as server, aiohttp.ClientSession() as http:
        async with http.ws_connect(gw.url) as ws:
            await message(ws)
            await ws.send_str(identify(intents=1))
            await message(ws)
            gw.dispatch('USER_UPDATE', p.user(1))
            await server.flush()
            for seq in (None, 1, 2, 3):
                await ws.send_str(json.dumps(dict(op=1, d=seq)))
            await message(ws)
            for _ in range(4):
                assert json.loads(await message(ws))['op'] == 11
            gw.check('heartbeat sequence')


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
@pytest.mark.xfail(strict=True, raises=AttributeError, reason='Client.connect reads self.ws.sequence before the first HELLO')
async def test_prehello(memory):
    client = discord.Client(intents=discord.Intents.none(), guild_ready_timeout=0)
    async with Server(Gateway(lambda: 0), Plan(first=7)) as server:
        async with server.running(client, memory=memory, reconnect=False) as task:
            await asyncio.wait_for(until(lambda: client.is_ready() or task.done()), 10)
            if task.done():
                task.result()
            assert client.is_ready() and server.wires[-1].conn.data(2)


@pytest.mark.asyncio
async def test_threshold():
    client = discord.Client(intents=discord.Intents.none(), guild_ready_timeout=0)
    async with Server(Gateway(lambda: 0)) as server:
        async with server.running(client, memory=True, reconnect=False):
            await asyncio.wait_for(until(client.is_ready), 5)
            assert server.wires[0].conn.data(2)[0]['large_threshold'] == 250


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
async def test_fail_fast(memory):
    client = discord.Client(intents=discord.Intents.none(), guild_ready_timeout=0)

    async def exercise():
        async with server:
            async with server.running(client, memory=memory, reconnect=False):
                await asyncio.Event().wait()

    server = Server(Gateway(lambda: 0, shard_multiple=2))
    with pytest.raises(AssertionError, match='Unexpected gateway violation shard'):
        await asyncio.wait_for(exercise(), 5)
    assert len(server.wires) == 1
    assert all(w.closed and not w.encoder and not w.held and not w.conn.out for w in server.wires)


@pytest.mark.asyncio
async def test_held_cursor():
    gw = Gateway(lambda: 0, [p.guild(1)])
    async with Server(gw, Plan(hold={'GUILD_CREATE'})) as server:
        wire = await server.memory()
        await wire.send_str(identify(intents=1))
        await message(wire)
        await message(wire)
        await wire.abort()
        r = await server.memory(gw.resume_url)
        await r.send_str('{"op":6,"d":{"token":"test","session_id":"1","seq":2}}')
        assert r.conn.open
        await message(r)
        assert json.loads(await message(r)) == dict(op=9, d=False, t=None, s=None)
        gw.check('resume sequence')


@pytest.mark.asyncio
async def test_release_compressor():
    for method in METHODS:
        gw = Gateway(lambda: 0, [p.guild(1)])
        async with Server(gw, Plan(hold={'GUILD_CREATE'})) as server:
            wire = await server.memory(gw.url + ('?compress=' + method if method else ''))
            await wire.send_str(identify(intents=1))
            assert bool(wire.encoder) == bool(method) and wire.held
            await wire.close()
            assert not wire.encoder and not wire.held
            assert (await wire.receive()).type == aiohttp.WSMsgType.CLOSED


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
async def test_expired_rejoin(memory):
    class Client(discord.Client):
        async def before_identify_hook(self, shard_id, *, initial=False):
            pass

    now = 0
    gw = Gateway(lambda: now, policy=Policy(lifetime=1))
    client = Client(intents=discord.Intents.none(), guild_ready_timeout=0)
    hello = asyncio.Event()
    replies = []

    async def capture(wire):
        if wire.conn.received[-1]['op'] == 6:
            replies.extend(wire.conn.out)

    async with Server(gw, Plan(), Plan(hello_gate=hello, intercept=capture)) as server:
        async with server.running(client, memory=memory, reconnect=False):
            await asyncio.wait_for(until(client.is_ready), 5)
            first = gw.connections[0]
            first.signal(7)
            await server.flush()
            await asyncio.wait_for(until(lambda: len(server.wires) > 1 and not first.open), 5)
            now = 6
            gw.tick()
            hello.set()
            await asyncio.wait_for(until(lambda: len(gw.sessions) > 1), 5)
            _, retry, fresh = gw.connections
            assert retry.data(1) == [1] and retry.data(6)[0]['seq'] == 1
            assert [(m['op'], m['d']) for m in replies] == [(9, False)]
            assert fresh.data(2) and fresh.session is not first.session


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
@pytest.mark.parametrize(
    'activity',
    [
        discord.Game('hi'),
        discord.Streaming(name='live', url='https://www.twitch.tv/test'),
        discord.Activity(name='music', type=discord.ActivityType.listening, details='song'),
        discord.CustomActivity('hello', emoji='!'),
    ],
)
async def test_client_activity(memory, activity):
    gw = Gateway(lambda: 0)
    client = discord.Client(intents=discord.Intents.none(), activity=activity, guild_ready_timeout=0)
    async with Server(gw) as server:
        async with server.running(client, memory=memory, reconnect=False):
            await asyncio.wait_for(until(client.is_ready), 5)
            c = gw.connections[0]
            assert c.session and c.session.presence['activities'] == [activity.to_dict()]
            await client.change_presence(activity=activity)
            await asyncio.wait_for(until(lambda: bool(c.data(3))), 5)
            assert c.session.presence == c.data(3)[0]
            assert c.session.presence['activities'] == [activity.to_dict()]


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
async def test_spotify(memory):
    spotify: Any = discord.Spotify(session_id='test')
    with pytest.raises(TypeError, match='BaseActivity'):
        discord.Client(intents=discord.Intents.none(), activity=spotify)
    client = discord.Client(intents=discord.Intents.none(), guild_ready_timeout=0)
    async with Server(Gateway(lambda: 0)) as server:
        async with server.running(client, memory=memory, reconnect=False):
            await asyncio.wait_for(until(client.is_ready), 5)
            with pytest.raises(TypeError, match='BaseActivity'):
                await client.change_presence(activity=spotify)
            assert not server.wires[0].conn.data(3)


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
async def test_cancel_close(memory):
    client = discord.Client(intents=discord.Intents.none(), guild_ready_timeout=0)
    async with Server(Gateway(lambda: 0), Plan(close_gate=asyncio.Event())) as server:
        with pytest.raises(AssertionError, match='test failure'):
            async with server.running(client, memory=memory, reconnect=False):
                await asyncio.wait_for(until(client.is_ready), 5)
                closing = asyncio.create_task(client.close())
                await asyncio.wait_for(until(client.is_closed), 5)
                await asyncio.sleep(0)
                closing.cancel()
                await asyncio.gather(closing, return_exceptions=True)
                raise AssertionError('test failure')
        assert getattr(client.http, '_HTTPClient__session').closed


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
@pytest.mark.parametrize('malformed', [True, False])
async def test_send_failure(memory, malformed):
    async def fail(wire):
        if wire.conn.received[-1]['op'] == 3:
            raise ConnectionResetError('marker')

    client = discord.Client(intents=discord.Intents.none(), guild_ready_timeout=0)
    server = Server(Gateway(lambda: 0), Plan(intercept=fail))

    async def exercise():
        async with server:
            async with server.running(client, memory=memory, reconnect=False):
                await until(client.is_ready)
                if malformed:
                    await client.ws.socket.send_str('bad')
                else:
                    await client.change_presence(status=discord.Status.online)
                await asyncio.Event().wait()

    error = AssertionError if malformed else ConnectionResetError
    with pytest.raises(error, match='Unexpected gateway violation decode' if malformed else 'marker'):
        await asyncio.wait_for(exercise(), 5)
    assert all(w.closed for w in server.wires)
    assert getattr(client.http, '_HTTPClient__session').closed


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
async def test_cancel_identify(memory):
    started = asyncio.Event()

    class Client(discord.Client):
        async def before_identify_hook(self, shard_id, *, initial=False):
            started.set()
            await asyncio.Event().wait()

    client = Client(intents=discord.Intents.none())
    before = set(threading.enumerate())
    async with Server(Gateway(lambda: 0)) as server:
        async with server.running(client, memory=memory, reconnect=False):
            await asyncio.wait_for(started.wait(), 5)
        assert server.wires[0].closed
    for t in set(threading.enumerate()) - before:
        if isinstance(t, KeepAliveHandler):
            await asyncio.get_running_loop().run_in_executor(None, t.join, 1)
            assert not t.is_alive()


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
async def test_interrupted_replay(memory):
    # specs/discord-behaviour.md section 5. Break after RESUME, before reading the replay.
    gw = Gateway(lambda: 0)
    async with Server(gw, Plan(), Plan(hold={'USER_UPDATE', 'RESUMED'})) as server, aiohttp.ClientSession() as http:

        async def connect(url):
            socket = await server.memory(url) if memory else await http.ws_connect(url)
            assert json.loads(await message(socket))['op'] == 10
            return socket

        first = await connect(gw.url)
        await first.send_str(identify())
        ready = json.loads(await message(first))
        await first.close(code=4000)
        await asyncio.wait_for(until(lambda: not gw.connections[0].open), 5)
        gw.dispatch('USER_UPDATE', p.user(1))
        data = dict(token='test', session_id=ready['d']['session_id'], seq=ready['s'])
        attempt = json.dumps(dict(op=6, d=data))
        second = await connect(gw.resume_url)
        await second.send_str(attempt)
        await asyncio.wait_for(until(lambda: len(server.wires[1].held) == 2), 5)
        assert [m['s'] for m in server.wires[1].held] == [2, 3]
        await server.wires[1].abort()
        await second.close()
        third = await connect(gw.resume_url)
        await third.send_str(attempt)
        assert json.loads(await message(third)) == dict(op=9, d=False, t=None, s=None)
        await third.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
async def test_live_takeover(memory):
    # specs/discord-behaviour.md section 5. The original connection stays open.
    gw = Gateway(lambda: 0)
    async with Server(gw) as server, aiohttp.ClientSession() as http:
        connect = server.memory if memory else http.ws_connect
        old = await connect(gw.url)
        await message(old)
        await old.send_str(identify())
        ready = json.loads(await message(old))
        new = await connect(gw.resume_url)
        await message(new)
        beat = json.dumps(dict(op=1, d=ready['s']))
        await new.send_str(beat)
        assert json.loads(await message(new))['op'] == 11
        data = dict(token='test', session_id=ready['d']['session_id'], seq=ready['s'])
        await new.send_str(json.dumps(dict(op=6, d=data)))
        assert json.loads(await message(new))['t'] == 'RESUMED'
        assert json.loads(await message(old))['op'] == 9
        await old.send_str(beat)
        assert json.loads(await message(old))['op'] == 11
        await old.close()
        gw.dispatch('USER_UPDATE', p.user(1))
        await server.flush()
        assert json.loads(await message(new))['s'] == 3
        await new.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('cls', [discord.Client, discord.AutoShardedClient])
async def test_with_rest(cls):
    """A bot on the gateway and the HTTP fake at once. Only a user's message starts what happens."""
    guild = p.guild(5, channels=[p.channel(6)], members=[p.member(1), p.member(2, nick='nick')], member_count=2)
    gw = Gateway(asyncio.get_running_loop().time, [guild], privileged=PRIVILEGED)
    events: asyncio.Queue = asyncio.Queue()

    class Bot(cls):
        async def on_message(self, message):
            events.put_nowait(('message', message))
            if message.author != self.user:
                await (await message.reply('pong')).delete()

        async def on_message_delete(self, message):
            events.put_nowait(('delete', message))

        async def on_guild_role_create(self, role):
            events.put_nowait(('role', role))

        async def on_typing(self, channel, user, when):
            events.put_nowait(('typing', user))

    bot = Bot(intents=discord.Intents.all(), guild_ready_timeout=0)
    rest = Rest(gateways=[gw])
    async with Server(gw) as server, http_server(rest):
        server.link(rest.store)
        async with server.running(bot, login=False, reconnect=False):
            await asyncio.wait_for(until(bot.is_ready), 10)
            assert bot.user and bot.user.id == 1
            if isinstance(bot, discord.AutoShardedClient):
                assert '/gateway/bot' in [request.path for request in rest.requests]
            rest.store.write({'content': 'ping'}, time.time(), '6', author=p.user(2))
            seen = [await asyncio.wait_for(events.get(), 10) for _ in range(3)]
            assert [(kind, message.content) for kind, message in seen] == [
                ('message', 'ping'),
                ('message', 'pong'),
                ('delete', 'pong'),
            ]
            ping, pong = seen[0][1], seen[1][1]
            assert ping.guild.id == 5 and ping.author.nick == 'nick' and pong.reference.guild_id == 5
            server.dispatch('GUILD_ROLE_CREATE', dict(guild_id='5', role=p.role(8, name='new')))
            server.dispatch('TYPING_START', dict(guild_id='5', channel_id='6', user_id='2', timestamp=1))
            assert (await asyncio.wait_for(events.get(), 10))[1].name == 'new'
            assert (await asyncio.wait_for(events.get(), 10))[1].id == 2
    assert not server.flushes


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
async def test_event_before_reply(memory):
    """On the real Discord MESSAGE_CREATE came before the reply to the request (30 of 30)."""
    guild = p.guild(5, channels=[p.channel(6)], members=[p.member(1)], member_count=1)
    gw = Gateway(lambda: 0, [guild])
    client = discord.Client(intents=discord.Intents(guilds=True, guild_messages=True), guild_ready_timeout=0)
    rest = Rest(gateways=[gw], limits=Limits.measured(scale=0.01))
    plan = Plan()
    async with Server(gw, plan) as server, http_server(rest):
        server.link(rest.store)
        async with server.running(client, memory=memory, login=False):
            await asyncio.wait_for(until(client.is_ready), 10)
            channel = client.get_partial_messageable(6)
            for _ in range(4):  # The channel's rate limit is 5.
                sent = await channel.send('hello')
                assert sent.id in [message.id for message in client.cached_messages]

            # The other order
            plan.hold.add('MESSAGE_CREATE')
            sent = await channel.send('hello')
            assert sent.id not in [message.id for message in client.cached_messages]
            plan.hold.clear()
            await server.wires[0].release()
            await asyncio.wait_for(until(lambda: sent.id in [m.id for m in client.cached_messages]), 5)


@pytest.mark.asyncio
@pytest.mark.parametrize('event_first', [True, False])
@pytest.mark.parametrize('memory', [True, False])
async def test_reply_without_a_reader(memory, event_first):
    """A bot that doesn't read its events still gets the replies to its requests."""
    gw = Gateway(lambda: 0, [p.guild(5, channels=[p.channel(6)], members=[p.member(1)], member_count=1)])
    rest = Rest(gateways=[gw])
    async with Server(gw) as server, http_server(rest) as url, aiohttp.ClientSession() as http:
        server.link(rest.store, event_first=event_first)
        ws = await (server.memory() if memory else http.ws_connect(gw.url))
        await message(ws)
        await ws.send_str(identify(intents=1 << 9 | 1))
        assert [json.loads(await message(ws))['t'] for _ in range(2)] == ['READY', 'GUILD_CREATE']
        async with http.post(
            f'{url}/channels/6/messages', json=dict(content='hello'), headers=dict(Authorization='Bot test')
        ) as reply:
            assert reply.status == 200
        assert bool(rest.requests[-1].arrivals) == event_first
        assert json.loads(await message(ws))['t'] == 'MESSAGE_CREATE'
        await ws.close()


@pytest.mark.parametrize('reads_after,answered_after', [(0.05, 0.05), (3600, 0.1)])
@fake_clock
async def test_reply_waits_for_the_reader(reads_after, answered_after):
    """The reply waits until the bot has read the event, but only 0.1 s."""
    now = asyncio.get_running_loop().time
    gw = Gateway(lambda: 0, [p.guild(5, channels=[p.channel(6)], members=[p.member(1)], member_count=1)])
    rest = Rest(gateways=[gw])
    server = Server(gw)
    server.link(rest.store)
    ws = await server.memory()
    await ws.send_str(identify(intents=1 << 9 | 1))
    for _ in range(3):
        await message(ws)
    with http_memory(rest):
        async with aiohttp.ClientSession() as http:
            start = now()

            async def ask():
                url = 'https://discord.com/api/v10/channels/6/messages'
                headers = dict(Authorization='Bot test')
                async with http.request('POST', url, json=dict(content='hello'), headers=headers) as reply:
                    assert reply.status == 200
                return now() - start

            asking = asyncio.create_task(ask())
            await asyncio.sleep(reads_after)
            assert json.loads(await message(ws))['t'] == 'MESSAGE_CREATE'
            reading = asyncio.create_task(ws.receive())
            assert await asking == pytest.approx(answered_after, abs=0.01)
            reading.cancel()
    await ws.close()
    await server.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
async def test_refusals(memory):
    """A server that takes the connection, and then refuses the login, or is about to end the connection."""
    gate = asyncio.Event()
    gw = Gateway(lambda: 0)
    plans = Plan(login=4000), Plan(login=9), Plan(first=4000, hello_gate=gate)
    async with Server(gw, *plans) as server, aiohttp.ClientSession() as http:

        def connect():
            return server.memory() if memory else http.ws_connect(gw.url)

        for answer in (4000, 9):
            ws = await connect()
            assert json.loads(await message(ws))['op'] == 10
            await ws.send_str(identify())
            msg = await ws.receive(timeout=5)
            assert (msg.data if answer == 4000 else json.loads(msg.data)['op']) == answer
            await ws.close()

        opening = asyncio.ensure_future(connect())
        await asyncio.wait_for(until(lambda: len(server.wires) == 3), 5)
        await server.flush()
        reading = asyncio.ensure_future(opening if memory else (await opening).receive())
        assert not (await asyncio.wait({reading}, timeout=0.05))[0]
        gate.set()
        msg = await reading
        msg = await msg.receive() if memory else msg
        assert msg.type == aiohttp.WSMsgType.CLOSE and msg.data == 4000
        await opening.result().close()
        assert not gw.sessions


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
async def test_seen(memory):
    """After seen() the client has handled what was sent, and has not only received it."""
    gw = Gateway(lambda: 0)
    client = discord.Client(intents=discord.Intents.none(), guild_ready_timeout=0)
    async with Server(gw) as server:
        async with server.running(client, memory=memory):
            await asyncio.wait_for(until(client.is_ready), 10)
            (wire,) = server.wires
            assert client.user
            for number in range(20):
                beats = len(wire.conn.data(1))  # The client's own first one may still be on its way.
                gw.dispatch('USER_UPDATE', p.user(1, username=f'name{number}'))
                wire.conn.signal(1)
                await asyncio.wait_for(wire.seen(), 5)
                assert client.user.name == f'name{number}' and len(wire.conn.data(1)) > beats

        ws = await server.memory() if memory else None
        async with aiohttp.ClientSession() as http:
            ws = ws or await http.ws_connect(gw.url)
            waiting = asyncio.ensure_future(server.wires[-1].seen())
            assert not (await asyncio.wait({waiting}, timeout=0.05))[0]
            await message(ws)
            # The client has taken everything, but hasn't come back for more.
            again = asyncio.ensure_future(server.wires[-1].seen())
            if memory:  # On loopback aiohttp may answer the ping together with the message before it.
                assert not (await asyncio.wait({again}, timeout=0.05))[0]
            reading = asyncio.ensure_future(ws.receive())
            await asyncio.wait_for(asyncio.gather(waiting, again), 5)
            assert not reading.done()
            waiting = asyncio.ensure_future(server.wires[-1].seen())
            reading.cancel()
            await ws.close()
            await asyncio.wait_for(waiting, 5)


@pytest.mark.parametrize('turns', range(6))
def test_seen_between_turns(turns):
    """wait_for() can take a few turns to pass a message on. During these the client hasn't handled it."""

    async def scenario():
        gw = Gateway(lambda: 0)
        server = Server(gw)
        client = discord.Client(intents=discord.Intents.none(), guild_ready_timeout=0)
        async with server.running(client, memory=True):
            await asyncio.wait_for(until(client.is_ready), 600)
            (wire,) = server.wires
            await wire.seen()
            gw.dispatch('USER_UPDATE', p.user(1, username='new'))
            await wire.flush()
            for _ in range(turns):
                await asyncio.sleep(0)
            await wire.seen()
            assert client.user and client.user.name == 'new'
        await server.cleanup()

    run(scenario())


@pytest.mark.asyncio
async def test_pause():
    """A server that hangs doesn't answer a close frame either."""
    now = [0.0]
    async with Server(Gateway(lambda: now[0])) as server, aiohttp.ClientSession() as http:
        for resumed in (True, False):
            async with http.ws_connect(server.gateway.url) as ws:
                await message(ws)
                wire = server.wires[-1]
                wire.pause()
                await ws.send_str(identify())
                closing = asyncio.ensure_future(ws.close())
                assert not (await asyncio.wait({closing}, timeout=0.05))[0]
                assert not wire.conn.received and not wire.closed
                if resumed:
                    wire.resume()
                    await asyncio.wait_for(until(lambda: wire.closed), 5)
                    assert [m['op'] for m in wire.conn.received] == [2] and wire.close_code == 1000
                else:
                    await wire.abort()
                    assert not wire.conn.received
                await asyncio.wait_for(closing, 5)

        async with http.ws_connect(server.gateway.url) as ws:
            await message(ws)
            wire = server.wires[-1]
            await asyncio.sleep(0.05)  # The server waits for a message by now, and the next one is the close frame.
            wire.pause()
            closing = asyncio.ensure_future(ws.close())
            assert not (await asyncio.wait({closing}, timeout=0.05))[0]
            wire.resume()
            await asyncio.wait_for(closing, 5)

        now[0] = 5
        wire = await server.memory()
        wire.pause()
        writing = asyncio.ensure_future(wire.send_str(identify()))
        assert not (await asyncio.wait({writing}, timeout=0.05))[0]
        wire.resume()
        await writing
        assert wire.conn.session
        await wire.close()

    server = Server(Gateway(time.monotonic))
    client = discord.Client(intents=discord.Intents.none(), guild_ready_timeout=0)
    async with server:
        async with server.running(client):
            await asyncio.wait_for(until(client.is_ready), 10)
            server.wires[-1].pause()
            leaving = time.monotonic()
        assert time.monotonic() - leaving < 5  # aiohttp waits 10 seconds for the answer to a close frame


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
async def test_serving(memory):
    """A test can start, close and reopen the client itself."""
    gw = Gateway(lambda: 0)
    client = discord.Client(intents=discord.Intents.none(), guild_ready_timeout=0)
    async with Server(gw) as server:
        with server.serving(client, memory=memory):
            for number in (1, 2):
                client.http.connector = discord.utils.MISSING
                async with client:
                    running = asyncio.ensure_future(client.start('test'))
                    await asyncio.wait_for(until(client.is_ready), 10)
                    await client.close()
                    await running
                assert len(gw.sessions) == number and server.wires[-1].closed
                client.clear()
                gw.now = lambda: 5
        assert 'request' not in vars(client.http) and 'ws_connect' not in vars(client.http)
