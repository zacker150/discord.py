"""A fake Discord for one guild, and the real library on top of it.

Everything in ``discord`` is real except two things: the main gateway's socket (`Gateway`) and the voice
websocket (`VoiceSocket`). Joins and leaves go out through `Guild.change_voice_state`. Events come back, in order
and after `latency` seconds, through `ConnectionState.parse_voice_state_update` and `parse_voice_server_update`.
"""

from __future__ import annotations

import asyncio
import contextlib
from unittest.mock import Mock

from discord import Client, Intents
from discord.errors import ConnectionClosed
from discord.gateway import DiscordVoiceWebSocket
from discord.guild import Guild
from discord.user import ClientUser

A, B = 10, 11
BOT = 5


class VoiceSocket:
    """The library's end of one voice websocket."""

    def __init__(self, discord, connection, token):
        self.discord, self.connection, self.token = discord, connection, token
        self.secret_key = None
        self.seq_ack = -1
        self.closed = asyncio.get_running_loop().create_future()

    async def poll_event(self):
        if self.closed.done() or self.secret_key is not None:
            code = await asyncio.shield(self.closed)
            raise ConnectionClosed(Mock(close_code=code), shard_id=None, code=code)
        await self.discord.gates['handshake'].wait()
        if self.token != self.discord.token or self.discord.rejections > 0:
            self.discord.rejections -= 1
            self.end(4006)
            return
        self.connection.ip, self.connection.port = '127.0.0.1', 1
        self.secret_key = b'key'
        self.discord.on_handshake()

    def end(self, code):
        if not self.closed.done():
            self.closed.set_result(code)

    async def close(self, code=1000):
        # As in aiohttp: only the first close waits for the server's reply.
        if not self.closed.done():
            self.end(code)
            await self.discord.gates['close'].wait()

    @property
    def healthy(self):
        return not self.closed.done() and self.token == self.discord.token


class Gateway:
    open = True

    def __init__(self, discord):
        self.discord = discord

    async def voice_state(self, guild_id, channel_id, self_mute=False, self_deaf=False):
        self.discord.receive(channel_id)
        # The frame is written. aiohttp waits here if the transport is paused.
        await self.discord.gates['sent'].wait()

    async def close(self, code=1000):
        self.open = False


class Discord:
    def __init__(self, latency=0.01):
        self.latency = latency
        self.place = None  # Where Discord has the bot.
        self.token = 0  # Of the current voice server.
        self.ops = []  # What the library asked for: channel IDs, or None to leave.
        self.sockets = []
        self.ignore_joins = False  # As for a full channel.
        self.closes_moved_sockets = True
        self.state_first = True  # The order of the two events. Discord doesn't promise one.
        self.rejections = 0
        self.on_handshake = lambda: None
        self.reads = True  # Whether the library reads its gateway.
        self.gates = {name: asyncio.Event() for name in ('open', 'handshake', 'close', 'sent')}
        for gate in self.gates.values():
            gate.set()

        self.client = Client(intents=Intents(guilds=True, voice_states=True))
        loop = asyncio.get_running_loop()
        self.client.loop = self.client.http.loop = loop
        self.state = self.client._connection
        self.state.loop = loop
        self.state.user = ClientUser(
            state=self.state, data={'id': str(BOT), 'username': 'bot', 'discriminator': '0', 'avatar': None}
        )
        self.client.ws = Gateway(self)
        me = {'user': {'id': str(BOT), 'username': 'bot', 'discriminator': '0', 'avatar': None}, 'roles': []}
        me.update(joined_at='2020-01-01T00:00:00+00:00', deaf=False, mute=False, flags=0)
        channels = [
            {'id': str(i), 'type': 2, 'name': str(i), 'position': 0, 'bitrate': 64000, 'user_limit': 0} for i in (A, B)
        ]
        self.guild = Guild(
            data={'id': '1', 'name': 'g', 'members': [me], 'channels': channels, 'roles': [], 'voice_states': []},
            state=self.state,
        )
        self.state._add_guild(self.guild)
        self.a, self.b = self.guild.get_channel(A), self.guild.get_channel(B)
        self.pending = 0  # Events the library hasn't got yet.
        self._events = asyncio.Queue()
        self._sender = asyncio.ensure_future(self._send_events())

    # What Discord does

    def receive(self, channel_id):
        self.ops.append(channel_id)
        if channel_id is None:
            self.kick()
        elif not self.ignore_joins:
            self.move(channel_id)

    def kick(self):
        if self.place is not None:
            self.place = None
            self.token += 1
            self._end_socket(4014)
            self.event('state', None)

    def move(self, channel_id):
        if channel_id == self.place:
            self.event('state', channel_id)  # Nothing has changed, so there's no new voice server.
            return
        moved = self.place is not None
        self.place = channel_id
        self.token += 1
        if moved and self.closes_moved_sockets:
            self._end_socket(4014)
        events = [('state', channel_id), ('server', self.token)]
        for kind, value in events if self.state_first else reversed(events):
            self.event(kind, value)

    def _end_socket(self, code):
        if self.sockets:
            self.sockets[-1].end(code)

    def event(self, kind, value):
        self.pending += 1
        self._events.put_nowait((asyncio.get_running_loop().time() + self.latency, kind, value))

    async def _send_events(self):
        while True:
            at, kind, value = await self._events.get()
            await asyncio.sleep(max(0, at - asyncio.get_running_loop().time()))
            self.pending -= 1
            if not self.reads:
                continue
            if kind == 'state':
                channel_id = None if value is None else str(value)
                self.state.parse_voice_state_update(
                    {
                        'guild_id': '1',
                        'channel_id': channel_id,
                        'user_id': str(BOT),
                        'session_id': 's',
                        'deaf': False,
                        'mute': False,
                        'self_deaf': False,
                        'self_mute': False,
                        'self_video': False,
                        'suppress': False,
                        'request_to_speak_timestamp': None,
                    }
                )
            else:
                self.state.parse_voice_server_update({'guild_id': '1', 'token': f't{value}', 'endpoint': 'voice'})

    async def open_socket(self, connection, **_):
        token = int(connection.token[1:])
        await self.gates['open'].wait()
        self.sockets.append(VoiceSocket(self, connection, token))
        return self.sockets[-1]

    # What the tests ask

    @property
    def registered(self):
        return self.guild.voice_client

    def served(self, vc):
        """Discord and the library agree that `vc` is connected."""
        socket = vc._connection.ws
        return vc.is_connected() and bool(socket) and socket.healthy and vc.channel.id == self.place


@contextlib.asynccontextmanager
async def running(**kwargs):
    fake = Discord(**kwargs)
    original = DiscordVoiceWebSocket.from_connection_state
    DiscordVoiceWebSocket.from_connection_state = fake.open_socket
    try:
        yield fake
    finally:
        DiscordVoiceWebSocket.from_connection_state = original
        for gate in fake.gates.values():
            gate.set()
        mine = asyncio.current_task()
        others = [task for task in asyncio.all_tasks() if task is not mine]
        for task in others:
            task.cancel()
        await asyncio.gather(*others, return_exceptions=True)
        for vc in fake.client.voice_clients:
            vc._connection._socket_reader.stop()


async def until(predicate, timeout=2.0):
    """Wait for something that must happen."""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not predicate():
        assert loop.time() < end, 'it never happened'
        await asyncio.sleep(0.001)


async def quiet(discord):
    """Wait until every event has arrived, and its handler has run as far as it can."""
    await until(lambda: not discord.pending)
    for _ in range(5):
        await asyncio.sleep(0)


async def outcome(awaitable):
    """What awaiting this raises, or None."""
    try:
        await awaitable
    except (Exception, asyncio.CancelledError) as exc:
        return exc
