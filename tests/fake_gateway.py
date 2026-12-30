"""The real client, state and gateway classes for tests, with only the network and the clock replaced.

* `run(coro)` runs on an event loop whose clock jumps to the next timer when nothing else is ready,
  so a 30 second timeout takes no real time and every run is the same.
* `World` is a real `Client` (or `AutoShardedClient`) whose `DiscordWebSocket` objects are real too. Each one
  writes to a `FakeSocket`. Events from Discord go through the real `received_message`.
"""

from __future__ import annotations

import asyncio
import functools
import gc
import json
import selectors
import time

import aiohttp

import discord
from discord.gateway import DiscordWebSocket
from discord.shard import Shard


class JumpingSelector(selectors.SelectSelector):
    """Never sleeps: waiting for a timer moves the clock instead."""

    now = 0.0

    def select(self, timeout=None):
        ready = super().select(0)
        if not ready:
            if timeout is None:
                raise RuntimeError('the event loop would sleep forever')
            self.now += timeout
        return ready


def run(coro):
    """Returns the messages of exceptions that nobody handled, such as "Task exception was never retrieved"."""
    unhandled = []
    selector = JumpingSelector()
    loop = asyncio.SelectorEventLoop(selector)
    loop.time = lambda: selector.now
    real_time = time.time
    time.time = lambda: 1e9 + selector.now  # GatewayRatelimiter uses the wall clock.
    try:
        asyncio.set_event_loop(loop)
        loop.set_exception_handler(
            lambda _, context: unhandled.append(f'{context["message"]}: {context.get("exception")!r}')
        )
        try:
            loop.run_until_complete(asyncio.wait_for(coro, 100_000))
        finally:
            left = asyncio.all_tasks(loop)
            for task in left:
                task.cancel()
            loop.run_until_complete(asyncio.gather(*left, asyncio.sleep(0), return_exceptions=True))
        del left, coro
        gc.collect()
        return unhandled
    finally:
        time.time = real_time
        asyncio.set_event_loop(None)
        loop.close()


class FakeSocket:
    """The aiohttp socket. Raises what aiohttp raises once the connection is gone."""

    def __init__(self):
        self.sent = []
        self.closed = False
        self.broken = False  # The transport is closing: writes raise.
        self.blackhole = False  # The peer is gone but the transport doesn't know yet: writes vanish.
        self.close_code = None
        self.close_takes = 0  # seconds
        self.on_send = None

    async def send_str(self, data):
        if self.closed or self.broken:
            raise aiohttp.ClientConnectionResetError('Cannot write to closing transport')
        if self.blackhole:
            return
        self.sent.append(json.loads(data))
        if self.on_send is not None:
            await self.on_send(self.sent[-1])

    async def close(self, code=1000):
        await asyncio.sleep(self.close_takes)
        self.closed = True
        self.close_code = code


def user(id):
    return {'id': str(id), 'username': f'u{id}', 'discriminator': '0', 'avatar': None, 'global_name': None}


def member(id):
    return {
        'user': user(id),
        'roles': [],
        'joined_at': '2020-01-01T00:00:00+00:00',
        'deaf': False,
        'mute': False,
        'flags': 0,
    }


class World:
    def __init__(self, shards=None, **options):
        options.setdefault('intents', discord.Intents.all())
        self.shards = shards
        if shards is None:
            self.client = discord.Client(**options)
        else:
            self.client = discord.AutoShardedClient(shard_count=shards, **options)
            self.client._reconnect = True  # Set by connect().
        self.state = self.client._connection
        self.events = []
        dispatch = self.client.dispatch

        def record(event, *args):
            if event not in ('socket_event_type', 'connect', 'shard_connect'):
                self.events.append((event, *(getattr(a, 'id', a) for a in args)))
            dispatch(event, *args)

        self.client.dispatch = self.state.dispatch = record

    async def __aenter__(self):
        await self.client._async_setup_hook()
        self.ws = {}
        for shard in range(self.shards or 1):
            self.connect(shard)
        return self

    async def __aexit__(self, *_):
        pass

    def connect(self, shard=0):
        """Opens a new gateway connection for a shard, as `DiscordWebSocket.from_client` does."""
        ws = DiscordWebSocket(FakeSocket(), loop=self.client.loop)
        ws._discord_parsers = self.state.parsers
        ws._dispatch = self.client.dispatch
        ws.shard_id = shard
        self.ws[shard] = ws
        if self.shards is None:
            self.client.ws = ws
        else:
            self.state.shard_count = self.shards
            self.state.shard_ids = range(self.shards)
            holder = Shard(ws, self.client, lambda item: None)
            self.client._AutoShardedClient__shards[shard] = holder
        return ws

    # Discord's side.

    async def event(self, name, data, shard=0):
        await self.ws[shard].received_message(json.dumps({'op': 0, 't': name, 's': 1, 'd': data}))

    async def ready(self, *guilds, shard=0):
        await self.event(
            'READY',
            {
                'user': user(99),
                'session_id': 'x',
                'resume_gateway_url': 'wss://fake.invalid',
                'application': {'id': '5', 'flags': 0},
                'shard': [shard, self.shards or 1],
                'guilds': [{'id': str(g), 'unavailable': True} for g in guilds],
            },
            shard,
        )

    async def guild_create(self, guild, members=300, available=True, shard=0):
        """A guild that became available, or with `available=False` one the bot was just added to."""
        data = {'id': str(guild), 'name': 'g', 'member_count': members, 'members': [member(99)], 'large': members >= 250}
        if available:
            data['unavailable'] = False
        await self.event('GUILD_CREATE', data, shard)

    async def guild_down(self, guild, shard=0):
        await self.event('GUILD_DELETE', {'id': str(guild), 'unavailable': True}, shard)

    async def guild_gone(self, guild, shard=0):
        await self.event('GUILD_DELETE', {'id': str(guild)}, shard)

    async def member_removed(self, id, guild=1, shard=0):
        await self.event('GUILD_MEMBER_REMOVE', {'guild_id': str(guild), 'user': user(id)}, shard)

    def requests(self, shard=0):
        """The member requests that reached Discord on this connection."""
        return [m['d'] for m in self.ws[shard].socket.sent if m['op'] == 8]

    async def answer(self, request, ids=range(1, 4), index=0, count=1, shard=0):
        data = {
            'guild_id': str(request['guild_id']),
            'members': [member(i) for i in ids],
            'chunk_index': index,
            'chunk_count': count,
            'nonce': request['nonce'],
        }
        await self.event('GUILD_MEMBERS_CHUNK', data, shard)

    async def resumed(self, shard=0):
        await self.event('RESUMED', {}, shard)

    async def rate_limited(self, request, retry_after, shard=0):
        """Discord refuses a member request."""
        meta = {'guild_id': str(request['guild_id']), 'nonce': request['nonce']}
        await self.event('RATE_LIMITED', {'opcode': 8, 'retry_after': retry_after, 'meta': meta}, shard)

    async def log_in(self, *guilds, shard=0):
        """READY and small guilds that need no member request, until on_ready."""
        await self.ready(*guilds, shard=shard)
        for guild in guilds:
            await self.guild_create(guild, members=1, shard=shard)
        await asyncio.sleep(10)

    def chunk(self, guild=1, **kwargs):
        return asyncio.create_task(self.client.get_guild(guild).chunk(**kwargs))

    async def reopen(self):
        """close(), clear() and new connections that have had no READY yet."""
        await self.client.close()
        self.client.clear()
        await self.__aenter__()
        self.events.clear()

    def count(self, *event):
        return self.events.count(event)

    def use_up_rate_limit(self, shard=0):
        """The next send waits about 60 seconds, as after 110 sends in a minute."""
        limiter = self.ws[shard]._rate_limiter
        limiter.remaining, limiter.window = 0, time.time()


async def settle(turns=20):
    for _ in range(turns):
        await asyncio.sleep(0)


async def finishes(task, within=3600.0):
    """Whether a task ends by itself within an hour of virtual time."""
    done, _ = await asyncio.wait([task], timeout=within)
    return bool(done)


def scenario(function):
    """Runs a coroutine function as a test. It also fails if a task ended with an exception that nobody handled."""

    @functools.wraps(function)
    def test(*args, **kwargs):
        assert run(function(*args, **kwargs)) == []

    return test
