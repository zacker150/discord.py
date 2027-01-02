"""A real client on the shared fake gateway, which sends guilds and members only when the test says so.

The tests run on virtual time (`fake_clock`), so 30 seconds take no real time and every run is the same.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import gc
import json
import math
import time
from unittest import mock

import discord
from discord.backoff import ExponentialBackoff
from discord.ext import commands
from fakes import payloads
from fakes.clock import settle, until
from fakes.gateway import Gateway, Plan, Server

BOT = 99
BIG = 300  # Members. The guild is large, so the library asks for them, and waits 5 seconds for the answer.
HUGE = 300_000  # The same, but it waits 30 seconds. That is longer than it takes to get a new session.
OTHER_SHARD = 1 << 22  # A guild of shard 1 if there are two shards.


def member(id, **changes):
    return payloads.member(id, user=payloads.user(id, username=f'u{id}', bot=id == BOT), **changes)


def guild(id, members=1, **fields):
    """A large guild has the members 1 to 3. GUILD_CREATE has only the bot, because the others are offline."""
    ids = [BOT] if members < BIG else [BOT, 1, 2, 3]
    return payloads.guild(id, member_count=members, large=members >= BIG, members=[member(i) for i in ids], **fields)


class World:
    """Use it with `async with`. The client is logged in then, and has handled its READY, which lists `guilds`."""

    def __init__(self, *guilds, shards=None, manual=True, bot=False, reconnect=True, **options):
        # Heartbeats come from a thread in real time, so in virtual time the connection would seem dead
        options = {'intents': discord.Intents.all(), 'heartbeat_timeout': math.inf, **options}
        self.shards = shards
        self.start_options = {'reconnect': reconnect}
        if bot:
            options['command_prefix'] = '!'
        if shards is None:
            self.client = (commands.Bot if bot else discord.Client)(**options)
        else:
            self.client = (commands.AutoShardedBot if bot else discord.AutoShardedClient)(shard_count=shards, **options)
        self.state = self.client._connection
        loop = asyncio.get_running_loop()
        self.gateway = Gateway(lambda: loop.time(), map(guild, guilds), bot_id=BOT, privileged=0xFFFFFFFF, timeout=math.inf)
        self.server = Server(self.gateway)
        self.behavior = Plan(manual_guilds=manual, manual_members=manual)  # Of connections without a plan of their own
        self.server.hosts = {'/gw': self.behavior, '/resume': self.behavior}
        self.pause = 0.0  # Before the library connects again. Its own pauses are random, and the tests count seconds
        self.events = []
        self.seen = {'connect': 0, 'resumed': 0}  # How many READY and RESUMED the client has handled
        dispatch = self.client.dispatch

        def record(event, *args):
            if event in self.seen:
                self.seen[event] += 1
            if event not in ('socket_event_type', 'connect', 'shard_connect'):
                self.events.append((event, *(getattr(a, 'id', a) for a in args)))
            dispatch(event, *args)

        self.client.dispatch = self.state.dispatch = record

    async def __aenter__(self):
        self._running = self._run()
        return await self._running.__aenter__()

    async def __aexit__(self, *error):
        return await self._running.__aexit__(*error)

    @contextlib.asynccontextmanager
    async def _run(self):
        with mock.patch.object(ExponentialBackoff, 'delay', lambda _: self.pause):
            options = {'memory': True, 'shards': self.shards or 1, **self.start_options}
            async with self.server.running(self.client, **options) as self.task:
                await self.until(lambda: self.seen['connect'] == (self.shards or 1))
                yield self
        await self.server.cleanup()
        await settle()
        gc.collect()  # Futures with an exception that nobody has read tell the loop, and the test fails

    async def until(self, condition):
        await until(condition)

    # The connection

    def wire(self, shard=0):
        """The latest connection on which a shard has a session."""
        return next(w for w in reversed(self.server.wires) if w.conn.session and w.conn.session.shard == shard)

    def ws(self, shard=0):
        return self.state._get_websocket(shard_id=shard)

    def next(self, **behavior):
        """Set how the next connection behaves. See `Plan`."""
        self.server.plans.append(dataclasses.replace(self.behavior, **behavior))

    def behave(self, shard=0, **behavior):
        """Change how the current connection behaves. See `Plan`."""
        wire = self.wire(shard)
        wire.plan = dataclasses.replace(wire.plan, **behavior)

    def slow_sends(self, wait):
        """The write buffer is full. Member requests reach Discord, but each send returns only after `wait()`."""

        async def intercept(wire):
            if wire.conn.received[-1]['op'] == 8:
                await wait()

        self.behave(intercept=intercept)

    def use_up_rate_limit(self, shard=0):
        """The next send waits about 60 seconds, as after 110 sends in a minute."""
        limiter = self.ws(shard)._rate_limiter
        limiter.sent.extend([time.monotonic()] * limiter.max)

    async def flush(self):
        """Send what is queued. The client has handled it afterwards."""
        await self.server.flush()
        await settle()

    def handle(self, event, shard=0):
        """The client handles an event at once, without another turn of the event loop."""
        with contextlib.suppress(StopIteration):
            self.ws(shard).received_message(json.dumps(event)).send(None)
            raise AssertionError('The client waits for something')

    def arrive_now(self, shard=0):
        """The same for all events that are queued on the current connection."""
        conn = self.wire(shard).conn
        events, conn.out = conn.out, []
        for event in events:
            conn.deliver(event['s'])
            self.handle(event, shard)

    async def reconnect(self, shard=0, *, failed_login=False):
        """The connection breaks, and the session is resumed on a new one.

        With `failed_login`, the address for that first answers with a server error. The library then asks for a new session at the
        other address, and that connection ends before READY.
        """
        before = self.seen['resumed']
        if failed_login:
            self.next(refuse=503)
            self.next(login=4000)
        await self.wire(shard).abort()
        await self.until(lambda: self.seen['resumed'] > before)

    async def new_session(self, shard=0):
        """Discord ends the session. The library waits for 5 seconds and logs in again."""
        before = self.seen['connect']
        self.wire(shard).conn.signal(9, False)
        await self.server.flush()
        await self.until(lambda: self.seen['connect'] > before)

    async def reopen(self, **behavior):
        """close(), clear() and a new login, whose first connection has the given behavior."""
        await self.client.close()
        await self.task
        self.client.clear()
        self.events.clear()
        await asyncio.sleep(5)  # Discord takes one login in 5 seconds
        self.next(**behavior)
        self.task = asyncio.create_task(self.client.start(self.gateway.token))
        sessions = len(self.gateway.sessions)
        await self.until(lambda: len(self.gateway.sessions) == sessions + (self.shards or 1))
        await settle()

    # Guilds

    async def up(self, *guilds, members=1, **fields):
        """Guilds are available, for the first time in this session or after an outage."""
        for id in guilds:
            self.gateway.available(guild(id, members, **fields))
        await self.flush()

    async def join(self, id, members=1):
        """The bot was added to a guild."""
        self.gateway.join(guild(id, members))
        await self.flush()

    async def down(self, id):
        self.gateway.delete(id, outage=True)
        await self.flush()

    async def gone(self, id):
        """The bot was removed from a guild."""
        self.gateway.delete(id, outage=False)
        await self.flush()

    async def log_in(self, **fields):
        """All guilds arrive. They are small and need no member request. Then the client is ready."""
        await self.up(*map(int, self.gateway.guilds), **fields)
        await asyncio.sleep(10)
        assert self.client.is_ready()

    # Members

    def requests(self, shard=0):
        """The member requests that reached Discord on the current connection."""
        return self.wire(shard).conn.data(8)

    async def emit(self, name, data, shard=0):
        """Send an event about guild 1, or about the guild that `data` names."""
        self.wire(shard).conn.session.emit(name, {'guild_id': '1', **data})
        await self.flush()

    async def answer(self, request, ids=range(1, 4), index=0, count=1, shard=0):
        data = {'guild_id': str(request['guild_id']), 'nonce': request['nonce'], 'members': [member(i) for i in ids]}
        await self.emit('GUILD_MEMBERS_CHUNK', {**data, 'chunk_index': index, 'chunk_count': count}, shard)

    async def rate_limited(self, request, retry_after, shard=0):
        """Discord refuses a member request."""
        meta = {'guild_id': str(request['guild_id']), 'nonce': request['nonce']}
        self.wire(shard).conn.session.emit('RATE_LIMITED', {'opcode': 8, 'retry_after': float(retry_after), 'meta': meta})
        await self.flush()

    def chunk(self, guild=1, **options):
        return asyncio.create_task(self.client.get_guild(guild).chunk(**options))

    def count(self, *event):
        return self.events.count(event)


async def turns(n):
    """Let the event loop run n times."""
    for _ in range(n):
        await asyncio.sleep(0)


async def finishes(task, within=3600.0):
    """Whether a task ends by itself within an hour."""
    done, _ = await asyncio.wait([task], timeout=within)
    return bool(done)
