"""A voice server on 127.0.0.1, with a real websocket and real UDP, and a bot that joins it.

On the bot's side everything is the real library, except that `FakeCall` stands in for the main gateway. The server doesn't
encrypt anything: the tests that use it are about which packets arrive.
"""

import asyncio
import json
import select
import socket
import time
import types
from unittest.mock import Mock

import aiohttp
from aiohttp import web

from discord import voice_state
from discord.http import HTTPClient
from discord.voice_client import VoiceClient

IDENTIFY, SELECT_PROTOCOL, READY, HEARTBEAT, SESSION_DESCRIPTION, HEARTBEAT_ACK, HELLO = 0, 1, 2, 3, 4, 6, 8
MODE = 'aead_xchacha20_poly1305_rtpsize'


async def until(condition, timeout=5.0):
    """Whether `condition` became true in time."""
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        await asyncio.sleep(0.005)
    return condition()


def limit_select(monkeypatch):
    """Makes the reader see a socket whose descriptor is 1024 or higher, as on Linux: select() refuses it, poll() doesn't."""

    def limited(*_):
        raise ValueError('filedescriptor out of range in select()')

    class Poll:
        def register(self, sock, events):
            assert events == 1
            self.sock = sock

        def poll(self, milliseconds):
            return select.select([self.sock], [], [], milliseconds / 1000)[0]

    monkeypatch.setattr(voice_state, 'select', types.SimpleNamespace(select=limited, poll=Poll, POLLIN=1))
    monkeypatch.setattr(voice_state, 'sys', types.SimpleNamespace(platform='linux'), raising=False)


class VoiceServer(asyncio.DatagramProtocol):
    """Use it with `async with`."""

    def __init__(self, sees_port=None):
        self.sees_port = sees_port  # The port it tells the bot in IP discovery. The real one by default.
        self.bot = None  # The bot's address
        self.chosen = None  # What the bot said about itself in SELECT_PROTOCOL
        self.asked = asyncio.Event()

    async def __aenter__(self):
        app = web.Application()
        app.router.add_get('/', self.serve)
        self.runner = web.AppRunner(app, shutdown_timeout=1)
        await self.runner.setup()
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            port = probe.getsockname()[1]
        await web.TCPSite(self.runner, '127.0.0.1', port).start()
        self.endpoint = f'127.0.0.1:{port}'
        self.udp, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: self, local_addr=('127.0.0.1', 0), family=socket.AF_INET
        )
        return self

    async def __aexit__(self, *_):
        self.udp.close()
        await self.runner.cleanup()

    def datagram_received(self, data, addr):
        if data[1] == 1:  # IP discovery
            self.bot = addr
            self.answer()
            self.asked.set()

    def answer(self):
        """The answer to IP discovery. The number that repeats the SSRC is left at 0: the library doesn't rely on it."""
        reply = bytearray(74)
        reply[1], reply[3] = 2, 70
        reply[8:17] = b'127.0.0.1'
        reply[-2:] = (self.sees_port or self.bot[1]).to_bytes(2, 'big')
        self.say(bytes(reply))

    def say(self, data):
        self.udp.sendto(data, self.bot)

    async def serve(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)

        async def send(op, data):
            await ws.send_str(json.dumps({'op': op, 'd': data}))

        await send(HELLO, {'heartbeat_interval': 41250})
        async for message in ws:
            frame = json.loads(message.data)
            if frame['op'] == HEARTBEAT:
                await send(HEARTBEAT_ACK, frame['d'])
            elif frame['op'] == IDENTIFY:
                host, port = self.udp.get_extra_info('sockname')
                await send(READY, {'ssrc': 1, 'ip': host, 'port': port, 'modes': [MODE]})
            elif frame['op'] == SELECT_PROTOCOL:
                self.chosen = frame['d']['data']
                await send(SESSION_DESCRIPTION, {'mode': MODE, 'secret_key': [0] * 32, 'dave_protocol_version': 0})
        return ws


class FakeCall:
    """The main gateway, and one bot that it places on a voice server. Use it with `async with`."""

    def __init__(self, server):
        self.server = server  # None: the main gateway is down.
        self.token = 0

    async def __aenter__(self):
        loop = asyncio.get_running_loop()
        self.http = HTTPClient(loop)
        self.http._HTTPClient__session = aiohttp.ClientSession()
        connect = self.http.ws_connect
        # The library always asks for TLS.
        self.http.ws_connect = lambda url, **kwargs: connect(url.replace('wss://', 'ws://'), **kwargs)
        guild = types.SimpleNamespace(id=1, me=types.SimpleNamespace(voice=None), voice_client=None)
        guild.change_voice_state = self.change_voice_state
        channel = types.SimpleNamespace(id=10, guild=guild, _get_voice_client_key=lambda: (1, 'guild_id'))
        guild.get_channel = lambda _: channel
        connection = Mock(loop=loop, user=types.SimpleNamespace(id=42), http=self.http)
        self.bot = VoiceClient(Mock(_connection=connection, loop=loop), channel)
        self.state = self.bot._connection
        self.reader = self.state._socket_reader
        # The reader's thread begins by pausing itself. After the join, that would leave the bot deaf.
        assert await until(lambda: not self.reader._idle_paused)
        return self

    async def __aexit__(self, *_):
        try:
            await self.bot.disconnect(force=True)
        finally:
            await self.http._HTTPClient__session.close()

    async def change_voice_state(self, *, channel, **_):
        if self.server is None:
            raise ConnectionResetError('the gateway is down')
        if channel is not None:
            asyncio.ensure_future(self.placed())

    async def placed(self):
        await self.bot.on_voice_state_update({'channel_id': '10', 'session_id': 's'})
        await self.use(self.server)

    async def use(self, server):
        """Tell the bot which voice server to use. If it is connected to another one, this moves it."""
        self.token += 1
        self.server = server
        await self.bot.on_voice_server_update({'token': f't{self.token}', 'guild_id': '1', 'endpoint': server.endpoint})

    async def join(self, timeout=10.0):
        await self.bot.connect(reconnect=False, timeout=timeout)

    async def ended(self):
        """Whether the reader's thread ended."""
        return await until(lambda: not self.reader.is_alive(), 2)
