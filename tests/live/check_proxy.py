"""Every fault of the proxy, seen from both of its ends."""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import ssl
import struct
import subprocess
import time
from typing import Any, Dict, List

import aiohttp
import pytest
import yarl
from aiohttp import WSMsgType, web

from discord import utils
from events import Watch
from fake_server import Compressor
from proxy import DOWN, GATEWAY, UDP, UP, Proxy
from record import Privacy

pytestmark = pytest.mark.asyncio

STREAM = utils._ActiveDecompressionContext.COMPRESSION_TYPE


async def until(condition, seconds=10.0):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, 'waited too long'
        await asyncio.sleep(0.005)


class Voice(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.got: List[bytes] = []
        self.address: Any = None

    def connection_made(self, transport: Any) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr: Any) -> None:
        self.got.append(data)
        self.address = addr


class Far:
    """The far end: a gateway on /gateway/, another one on /other/, and a voice server on /."""

    def __init__(self) -> None:
        self.got: List[Any] = []  # messages, and at the end the code of the close frame or None
        self.paths: List[str] = []
        self.voice = Voice()
        self.number = 0

    async def start(self, **tls: Any) -> None:
        app = web.Application()
        for path in ('/gateway/', '/other/', '/'):
            app.router.add_get(path, self._serve)
        self.runner = web.AppRunner(app, shutdown_timeout=0.1)
        await self.runner.setup()
        await web.TCPSite(self.runner, '127.0.0.1', 0, **tls).start()
        self.host = f'127.0.0.1:{self.runner.addresses[0][1]}'

    async def _serve(self, request: web.Request) -> web.StreamResponse:
        self.paths.append(request.path)
        self.socket = web.WebSocketResponse(timeout=1.0)
        self.compress = Compressor(request.query.get('compress'))
        await self.socket.prepare(request)
        if request.path == '/':
            udp, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                lambda: self.voice, local_addr=('127.0.0.1', 0)
            )
            port = udp.get_extra_info('sockname')[1]
            await self.send(2, {'ssrc': 7, 'ip': '127.0.0.1', 'port': port, 'modes': []})
        while True:
            message = await self.socket.receive()
            if message.type is not WSMsgType.TEXT:
                self.got.append(message.data if message.type is WSMsgType.CLOSE else None)
                return self.socket
            self.got.append(json.loads(message.data))

    async def send(self, op: int, data: Any = None, **more: Any) -> None:
        packed = self.compress(json.dumps({'op': op, 'd': data, **more}))
        await (self.socket.send_str(packed) if isinstance(packed, str) else self.socket.send_bytes(packed))

    async def event(self, name: str, **data: Any) -> None:
        self.number += 1
        await self.send(0, {'guild_id': '1', **data}, t=name, s=self.number)

    async def message(self, content: str) -> None:
        await self.event('MESSAGE_CREATE', id='30', channel_id='5', author={'id': '10'}, content=content)


class Near:
    """The library's end."""

    def __init__(self, socket: aiohttp.ClientWebSocketResponse) -> None:
        self.socket = socket
        self.got: List[Any] = []  # as at the far end
        self.unpack = utils._ActiveDecompressionContext()
        self.reading = asyncio.ensure_future(self._read())

    async def _read(self) -> None:
        while True:
            message = await self.socket.receive()
            if message.type not in (WSMsgType.TEXT, WSMsgType.BINARY):
                self.got.append(message.data if message.type is WSMsgType.CLOSE else None)
                await self.socket.close()
                return
            text = message.data if message.type is WSMsgType.TEXT else self.unpack.decompress(message.data)
            assert text is not None
            self.got.append(json.loads(text))

    async def send(self, op: int, data: Any = None) -> None:
        await self.socket.send_str(json.dumps({'op': op, 'd': data}))

    @property
    def contents(self) -> List[Any]:
        return [message['d'].get('content') for message in self.got]


class Wires:
    """Both ends and the proxy."""

    def __init__(self, proxy: Proxy, far: Far, http: aiohttp.ClientSession) -> None:
        self.proxy, self.far, self.http = proxy, far, http

    async def connect(self, path: str = '/gateway/?v=10&encoding=json', scheme: str = 'ws') -> Near:
        near = Near(
            await self.http.ws_connect(self.proxy.address('bot-a', f'{scheme}://{self.far.host}{path}'), autoclose=False)
        )
        await asyncio.sleep(0)
        return near

    async def logged_in(self, compress: bool = False) -> Near:
        near = await self.connect('/gateway/?v=10&encoding=json' + (f'&compress={STREAM}' if compress else ''))
        await near.send(2, {'shard': None})
        await self.far.event('READY', guilds=[], session_id='a session')
        await until(lambda: near.got)
        near.got.clear()
        self.far.got.clear()
        return near

    @property
    def link(self) -> Any:
        link = self.proxy.link('bot-a')
        assert link is not None
        return link


@contextlib.asynccontextmanager
async def wires(**tls):
    far = Far()
    await far.start(**tls)
    watch = Watch(Privacy(), 1, {'10': 'bot-a'}, {'5'})
    try:
        async with Proxy(watch) as proxy, aiohttp.ClientSession() as http:
            yield Wires(proxy, far, http)
    finally:
        await far.runner.cleanup()


# Without faults


@pytest.mark.parametrize('compress', [False, True])
async def test_messages_go_through(compress):
    async with wires() as w:
        near = await w.logged_in(compress)
        for number in range(3):
            await w.far.message(f'down {number}')
            await near.send(3, f'up {number}')
        await until(lambda: len(near.got) == 3 and len(w.far.got) == 3)
        assert near.contents == ['down 0', 'down 1', 'down 2']
        assert [message['d'] for message in w.far.got] == ['up 0', 'up 1', 'up 2']


async def test_close_codes_go_through():
    async with wires() as w:
        near = await w.logged_in()
        await near.socket.close(code=1000)
        await until(lambda: w.far.got)
        assert w.far.got == [1000]

        near = await w.logged_in()
        await w.far.socket.close(code=4004)
        await until(lambda: near.got)
        assert near.got == [4004]
        assert w.proxy.log[-1].info == {'by': 'discord', 'code': 4004}


async def test_a_broken_connection_breaks_the_other_one():
    async with wires() as w:
        near = await w.logged_in()
        w.far.socket._req.transport.abort()  # type: ignore
        await until(lambda: near.got)
        assert near.got == [None]


# Gateway faults


async def test_cut():
    async with wires() as w:
        near = await w.logged_in()
        w.link.cut()
        await until(lambda: near.got and w.far.got)
        assert (near.got, w.far.got) == ([None], [None])
        assert w.proxy.link('bot-a') is None


@pytest.mark.parametrize('code', [1000, 4000, 4009])
async def test_close_with_a_code(code):
    async with wires() as w:
        near = await w.logged_in()
        await w.link.close(code)
        await until(lambda: near.got and w.far.got)
        # Discord doesn't get a close frame, so the session stays alive
        assert (near.got, w.far.got) == ([code], [None])


@pytest.mark.parametrize('ways', [(UP,), (DOWN,), ()])
async def test_stall(ways):
    async with wires() as w:
        near = await w.logged_in()
        w.link.stall(*ways)
        await w.far.message('1')
        await w.far.message('2')
        await near.send(3, '1')
        await near.send(3, '2')
        await asyncio.sleep(0.2)
        assert near.contents == ([] if DOWN in (ways or (DOWN,)) else ['1', '2'])
        assert len(w.far.got) == (0 if UP in (ways or (UP,)) else 2)
        w.link.flow()
        await until(lambda: len(near.got) == 2 and len(w.far.got) == 2)
        assert near.contents == ['1', '2']


async def test_a_stalled_connection_ends_when_the_library_gives_up():
    async with wires() as w:
        near = await w.logged_in()
        w.link.stall()
        await near.socket.close(code=4000)
        await until(lambda: w.far.got)
        assert w.far.got == [None]
        await asyncio.wait_for(w.proxy.idle(), 5)


@pytest.mark.parametrize('compress', [False, True])
async def test_delay_a_message(compress):
    async with wires() as w:
        near = await w.logged_in(compress)
        with w.proxy.hold(lambda m: m.info.get('content') == 'late', seconds=0.3) as hold:
            for content in ('late', '1', '2'):
                await w.far.message(content)
            await until(lambda: len(near.got) == 2)
            assert not hold.done.is_set()
            await asyncio.wait_for(hold.done.wait(), 5)
            await w.far.message('after')
            await until(lambda: len(near.got) == 4)
        assert near.contents == ['1', '2', 'late', 'after']
        # The sequence numbers still count up, as if Discord had sent it like this
        assert [message['s'] for message in near.got] == [2, 3, 4, 5]


@pytest.mark.parametrize('compress', [False, True])
async def test_change_the_order(compress):
    async with wires() as w:
        near = await w.logged_in(compress)
        with w.proxy.hold(lambda m: m.info.get('content') == 'a', until=lambda m: m.info.get('content') == 'b') as hold:
            for content in ('a', 'x', 'b', 'c'):
                await w.far.message(content)
            await until(lambda: len(near.got) == 4)
            assert hold.done.is_set()
        assert near.contents == ['x', 'b', 'a', 'c']
        assert [message['s'] for message in near.got] == [2, 3, 4, 5]


async def test_the_order_is_right_already():
    async with wires() as w:
        near = await w.logged_in()
        with w.proxy.hold(lambda m: m.info.get('content') == 'a', until=lambda m: m.info.get('content') == 'b') as hold:
            for content in ('b', 'a'):
                await w.far.message(content)
            await asyncio.wait_for(hold.done.wait(), 5)
        await until(lambda: len(near.got) == 2)
        assert near.contents == ['b', 'a']


async def test_what_is_held_is_sent_when_the_hold_ends():
    async with wires() as w:
        near = await w.logged_in()
        with w.proxy.hold(lambda m: m.info.get('content') == 'a', until=lambda m: False):
            await w.far.message('a')
            await asyncio.sleep(0.1)
            assert not near.got
        await until(lambda: near.got)


async def test_delay_a_message_of_the_library():
    async with wires() as w:
        near = await w.logged_in()
        with w.proxy.hold(lambda m: m.way == UP and m.what == 'voice state', seconds=0.2):
            await near.send(4, {'channel_id': '5'})
            await near.send(3, 'on time')
            await until(lambda: len(w.far.got) == 2)
        assert [message['op'] for message in w.far.got] == [3, 4]


async def test_say():
    async with wires() as w:
        near = await w.logged_in()
        await w.link.say({'op': 7, 'd': None})
        await until(lambda: near.got)
        assert near.got == [{'op': 7, 'd': None}]
        assert not w.far.got


async def test_refuse_with_a_status():
    async with wires() as w:
        with w.proxy.refuse(503, lambda link: link.kind == GATEWAY) as refusal:
            with pytest.raises(aiohttp.WSServerHandshakeError) as error:
                await w.connect()
            assert error.value.status == 503
            await w.connect('/?v=8')  # doesn't match
        await w.connect()
        assert refusal.count == 1
        assert w.far.paths == ['/', '/gateway/']


async def test_refuse_with_a_reset():
    async with wires() as w:
        with w.proxy.refuse('reset', lambda link: True) as refusal:
            with pytest.raises((aiohttp.ClientError, ConnectionError)):
                await w.connect()
        # aiohttp may try once more by itself
        assert refusal.count and not w.far.paths


async def test_refuse_with_silence():
    async with wires() as w:
        with w.proxy.refuse('silent', lambda link: True):
            near = await w.connect()
            await asyncio.sleep(0.2)
            assert not near.got and not w.far.paths
            await near.socket.close()
        await asyncio.wait_for(w.proxy.idle(), 5)


async def test_let_a_connection_wait():
    async with wires() as w:
        with w.proxy.refuse('wait', lambda link: True):
            connecting = asyncio.ensure_future(w.connect())
            await asyncio.sleep(0.2)
            assert not connecting.done() and not w.far.paths
        await asyncio.wait_for(connecting, 5)
        assert w.far.paths == ['/gateway/']


async def test_the_server_refuses():
    async with wires() as w:
        with pytest.raises(aiohttp.WSServerHandshakeError) as error:
            await w.connect('/nothing-here/?v=10&encoding=json')
        assert error.value.status == 404


async def test_redirect():
    async with wires() as w:
        w.proxy.redirect = lambda link: yarl.URL(f'ws://{w.far.host}/other/').with_query(link.url.query)
        await w.connect()
        assert w.far.paths == ['/other/']


async def test_one_login_too_many():
    async with wires() as w:
        w.proxy.allowed['bot-a'] = 1
        await w.logged_in()
        near = await w.connect()
        await near.send(2, {'token': 'secret'})
        await until(lambda: near.got)
        assert near.got == [None]
        assert {'op': 2, 'd': {'token': 'secret'}} not in w.far.got
        assert len(w.proxy.logins['bot-a']) == 1


async def test_a_resumed_connection_belongs_to_its_shard():
    async with wires() as w:
        for shard in (0, 1):
            near = await w.connect()
            await near.send(2, {'shard': [shard, 2]})
            await until(lambda: len(w.far.got) == shard + 1)
            await w.far.event('READY', guilds=[], session_id=f'session {shard}')
            await until(lambda: near.got)
        link = w.proxy.link('bot-a', shard=0)
        assert link is not None
        link.cut()
        near = await w.connect()
        await near.send(6, {'session_id': 'session 0', 'seq': 1})
        await until(lambda: any(isinstance(message, dict) and message['op'] == 6 for message in w.far.got))
        await w.far.event('RESUMED')
        await until(lambda: near.got)
        link = w.proxy.link('bot-a', shard=0)
        assert link is not None and link.number == 3


# TLS


async def test_certificates_are_checked(tmp_path):
    openssl = shutil.which('openssl')
    if openssl is None:
        pytest.skip('needs openssl')
    key, cert = str(tmp_path / 'key.pem'), str(tmp_path / 'cert.pem')
    command = [openssl, 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '2', '-subj', '/CN=localhost']
    names = ['-addext', 'subjectAltName=IP:127.0.0.1']
    subprocess.run([*command, *names, '-keyout', key, '-out', cert], check=True, capture_output=True)
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(cert, key)
    async with wires(ssl_context=server) as w:
        with pytest.raises((aiohttp.ClientError, ConnectionError)):
            await w.connect(scheme='wss')
        assert w.proxy.log[-1].info == {'how': 'ClientConnectorCertificateError', 'by': 'network'}
        assert not w.far.paths
        # The same server is fine for somebody who knows this certificate
        w.proxy.tls = ssl.create_default_context(cafile=cert)
        await w.connect(scheme='wss')
        assert w.far.paths == ['/gateway/']


# Voice


class Call:
    """The library's UDP socket, connected through the proxy."""

    def __init__(self, w: Wires, near: Near) -> None:
        self.w, self.near, self.voice = w, near, Voice()

    async def open(self) -> None:
        await until(lambda: self.near.got)
        self.ready: Dict[str, Any] = self.near.got[0]['d']
        await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: self.voice, remote_addr=(self.ready['ip'], self.ready['port'])
        )
        self.voice.transport.sendto(b'hello')
        await until(lambda: self.w.far.voice.got == [b'hello'])
        self.w.far.voice.got.clear()

    def up(self, number: int) -> None:
        self.voice.transport.sendto(packet(number))

    def down(self, number: int) -> None:
        self.w.far.voice.transport.sendto(packet(number), self.w.far.voice.address)

    @property
    def arrived(self) -> List[List[int]]:
        return [[struct.unpack_from('>H', data, 2)[0] for data in end.got] for end in (self.w.far.voice, self.voice)]


def packet(number: int) -> bytes:
    return struct.pack('>BBHII', 0x80, 0x78, number, 0, 7) + b'sound'


@contextlib.asynccontextmanager
async def call():
    async with wires() as w:
        call = Call(w, await w.connect('/?v=8'))
        await call.open()
        yield w, call, next(iter(w.proxy.links))


async def test_voice_packets_go_through():
    async with call() as (w, voice, _):
        assert voice.ready['port'] != w.far.voice.transport.get_extra_info('sockname')[1]
        voice.up(1)
        voice.down(2)
        await until(lambda: voice.arrived == [[1], [2]])
        assert w.proxy.packets == {('bot-a', UP): 2, ('bot-a', DOWN): 1}


@pytest.mark.parametrize('ways', [(UP,), (DOWN,), ()])
async def test_stall_voice_packets(ways):
    async with call() as (_, voice, link):
        link.stall_udp(*ways)
        voice.up(1)
        voice.down(1)
        await asyncio.sleep(0.2)
        assert voice.arrived == [[] if UP in (ways or (UP,)) else [1], [] if DOWN in (ways or (DOWN,)) else [1]]
        link.flow_udp()
        voice.up(2)
        voice.down(2)
        await until(lambda: all(2 in numbers for numbers in voice.arrived))
        # Unlike messages, packets are lost and not late
        assert voice.arrived == [[2] if UP in (ways or (UP,)) else [1, 2], [2] if DOWN in (ways or (DOWN,)) else [1, 2]]


async def test_cut_voice_packets():
    async with call() as (_, voice, link):
        link.cut_udp()
        await asyncio.sleep(0.05)
        voice.up(1)
        voice.down(1)
        await asyncio.sleep(0.2)
        assert voice.arrived == [[], []]
        assert not voice.near.got[1:]  # the websocket is still there


async def test_delay_and_reorder_voice_packets():
    async with call() as (w, voice, _):
        match = lambda m: m.kind == UDP and m.info.get('sequence') == 1
        with w.proxy.hold(match, seconds=0.2) as hold:
            for number in (1, 2, 3):
                voice.up(number)
            await until(lambda: voice.arrived[0] == [2, 3])
            await asyncio.wait_for(hold.done.wait(), 5)
        await until(lambda: voice.arrived[0] == [2, 3, 1])
        with w.proxy.hold(match, until=lambda m: m.info.get('sequence') == 2):
            for number in (1, 2, 3):
                voice.down(number)
            await until(lambda: voice.arrived[1] == [2, 1, 3])


async def test_cut_and_close_the_voice_websocket():
    async with call() as (_, voice, link):
        link.cut()
        await until(lambda: voice.near.got[1:])
        assert voice.near.got[1:] == [None]
    async with call() as (w, voice, link):
        await link.close(4015)
        await until(lambda: voice.near.got[1:] and w.far.got)
        assert (voice.near.got[1:], w.far.got) == ([4015], [None])
