"""A fake Discord for one guild, and the real library on top of it.

Everything in ``discord`` is real except two things: the main gateway's socket (`Gateway`) and the voice
websocket (`VoiceSocket`). Joins and leaves go out through `Guild.change_voice_state`. Events come back, in order
and after `latency` seconds, through `ConnectionState.parse_voice_state_update` and `parse_voice_server_update`.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
from unittest.mock import Mock

from discord import Client, Intents
from discord.backoff import ExponentialBackoff
from discord.errors import ConnectionClosed
from discord.gateway import DiscordVoiceWebSocket
from discord.guild import Guild
from discord.user import ClientUser

A, B = 10, 11
BOT = 5


class VoiceSocket:
    """The library's end of one voice websocket."""

    def __init__(self, discord, connection, token, seq_ack):
        self.discord, self.connection, self.token = discord, connection, token
        self.secret_key = None
        self.seq_ack = seq_ack
        self.closed = asyncio.get_running_loop().create_future()
        self.finished = False  # Whether close() got to its end.
        self.polls = 0  # After it closed.

    async def poll_event(self):
        if self.closed.done():
            # Nothing here gives way to other tasks, so without a limit, a client that never stops would hang the test.
            self.polls += 1
            if self.polls > 1000:
                raise RuntimeError('the client goes on receiving from a closed websocket')
        if self.closed.done() or self.secret_key is not None:
            code = await asyncio.shield(self.closed)
            raise ConnectionClosed(Mock(close_code=code), shard_id=None, code=code)
        await self.discord.gates['handshake'].wait()
        if self.connection.session_id is None or self.token != self.discord.token or self.discord.rejections > 0:
            self.discord.rejections -= 1
            self.end(self.discord.rejection_code)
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
            self.finished = True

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
        self.move_token = 0  # Of the first one after the last join or move.
        self.told_token = 0  # The same, when Discord sent the last state event that has arrived.
        self._told = collections.deque()
        self.held = None  # A list: events go there, and the test calls `arrive` for each.
        self.ops = []  # What the library asked for: channel IDs, or None to leave.
        self.sockets = []
        self.ignore_joins = False  # As for a full channel.
        self.closes_sockets = True  # After a leave or a move. Otherwise the library has to.
        self.state_first = True  # The order of the two events. Discord doesn't promise one.
        self.jitter = None  # A function: how much longer an event of a kind takes. Each kind stays in order.
        self._last = {'state': 0, 'server': 0, 'no server': 0}
        self.rejections = 0  # How many of the next handshakes fail.
        self.rejection_code = 4006
        self.on_handshake = lambda: None
        self.on_leave = lambda: None  # Just before Discord handles one.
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
        self._deliveries = 0  # How many come before their time.
        self._hurry = asyncio.Event()
        self._sender = asyncio.ensure_future(self._send_events())

    # What Discord does

    def new_server(self):
        """The voice server changes. The bot stays in its channel."""
        self.token += 1
        if self.closes_sockets:
            self._end_socket(4014)
        self.event('server', self.token)

    def receive(self, channel_id):
        self.ops.append(channel_id)
        if channel_id is None:
            self.on_leave()
            self.kick()
        elif not self.ignore_joins:
            self.move(channel_id)

    def kick(self):
        if self.place is not None:
            self.place = None
            self.token += 1
            if self.closes_sockets:
                self._end_socket(4014)
            self.event('state', None)

    def move(self, channel_id):
        if channel_id == self.place:
            self.event('state', channel_id)  # Nothing has changed, so there's no new voice server.
            return
        moved = self.place is not None
        self.place = channel_id
        self.token += 1
        self.move_token = self.token
        if moved and self.closes_sockets:
            self._end_socket(4014)
        events = [('state', channel_id), ('server', self.token)]
        for kind, value in events if self.state_first else reversed(events):
            self.event(kind, value)

    def _end_socket(self, code):
        if self.sockets:
            self.sockets[-1].end(code)

    def event(self, kind, value):
        self.pending += 1
        if kind == 'state':
            self._told.append(self.move_token)
        loop = asyncio.get_running_loop()
        at = loop.time() + self.latency
        if self.held is not None:
            self.held.append((kind, value))
        elif self.jitter is None:
            self._events.put_nowait((at, kind, value))
        else:
            at = self._last[kind] = max(at + self.jitter(kind), self._last[kind] + 1e-6)
            loop.call_at(at, self.arrive, kind, value)

    async def deliver(self, count):
        """Deliver the next events now, whatever the latency."""
        end = self.pending - count
        self._deliveries += count
        self._hurry.set()
        while self.pending > end:
            await asyncio.sleep(0)
        for _ in range(10):
            await asyncio.sleep(0)

    async def _wait_for(self, at):
        while self._deliveries == 0:
            delay = at - asyncio.get_running_loop().time()
            if delay <= 0:
                return
            self._hurry.clear()
            timer = asyncio.get_running_loop().call_later(delay, self._hurry.set)
            try:
                await self._hurry.wait()
            finally:
                timer.cancel()
        self._deliveries -= 1

    async def _send_events(self):
        while True:
            at, kind, value = await self._events.get()
            await self._wait_for(at)
            self.arrive(kind, value)

    def arrive(self, kind, value):
        self.pending -= 1
        if kind == 'state':
            self.told_token = self._told.popleft()
        if not self.reads:
            return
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
            endpoint = 'voice' if kind == 'server' else None  # Discord has none yet.
            self.state.parse_voice_server_update({'guild_id': '1', 'token': f't{value}', 'endpoint': endpoint})

    async def open_socket(self, connection, *, seq_ack=-1, **_):
        token = int(connection.token[1:])
        await self.gates['open'].wait()
        self.sockets.append(VoiceSocket(self, connection, token, seq_ack))
        return self.sockets[-1]

    # What the tests ask

    @property
    def registered(self):
        return self.guild.voice_client

    def served(self, vc):
        """Discord and the library agree that `vc` is connected."""
        connection = vc._connection
        if not vc.is_connected() or not connection.ws or connection.socket.fileno() == -1:
            return False
        return connection.ws.healthy and vc.channel.id == self.place

    def followed(self, vc):
        """`vc` is connected to the voice server of the channel that it was last told of, or to a later one."""
        return vc.is_connected() and vc._connection.ws.token >= self.told_token


@contextlib.contextmanager
def no_waiting():
    """The event loop's clock jumps to the next timer whenever there's nothing else to do."""
    loop = asyncio.get_running_loop()
    now, resolution = loop.time(), loop._clock_resolution
    selector = loop._selector
    original = selector.select

    def select(timeout=None):
        nonlocal now
        if timeout is None:
            events = original(30)  # Only a thread can end this.
            if not events:
                raise RuntimeError('everything waits for something else')
            return events
        events = original(0)
        if not events:
            now += timeout
        return events

    selector.select = select
    loop.time = lambda: now
    loop._clock_resolution = 1e-9
    try:
        yield
    finally:
        del selector.select, loop.time
        loop._clock_resolution = resolution


@contextlib.asynccontextmanager
async def running(*, threads=False, **kwargs):
    """A fake Discord. Time passes by itself, unless the test has `threads` that take real time."""
    with contextlib.nullcontext() if threads else no_waiting():
        async with _running(**kwargs) as fake:
            yield fake


@contextlib.asynccontextmanager
async def _running(**kwargs):
    fake = Discord(**kwargs)
    original = DiscordVoiceWebSocket.__dict__['from_connection_state']
    DiscordVoiceWebSocket.from_connection_state = fake.open_socket
    original_delay = ExponentialBackoff.delay
    # It's random. If it's shorter than events take to arrive, the client can take a kick for the answer to its leave.
    ExponentialBackoff.delay = lambda self: max(original_delay(self), 0.1)
    try:
        yield fake
    finally:
        DiscordVoiceWebSocket.from_connection_state = original
        ExponentialBackoff.delay = original_delay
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
