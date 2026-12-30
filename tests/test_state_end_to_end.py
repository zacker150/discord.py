"""Clients that log in to a fake Discord on 127.0.0.1, and load their guilds."""

from __future__ import annotations

import asyncio
import contextlib
import json

import pytest
from aiohttp import web

import discord
from fake_discord import FakeDiscord

FIRST_SHARD, OTHER_SHARD = 1, 1 << 22  # Guilds of the shards 0 and 1
GUILD_GAP = 0.5  # After this long without another guild, the client is ready


class GuildServer(FakeDiscord):
    """Its gateway sends the guilds only when the test says so, and counts the member requests."""

    def __init__(self):
        super().__init__()
        self.listed = {0: [], 1: []}  # The guilds in the READY of each shard
        self.sockets = {}
        self.identified = []  # Shard IDs
        self.requests = []  # Of guild members

    async def _gateway(self, request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        await self.send(socket, 10, {'heartbeat_interval': 40000})
        shard = 0
        async for message in socket:
            payload = json.loads(message.data)
            op, data = payload['op'], payload['d']
            if op == 1:
                await self.send(socket, 11)
            elif op == 2:
                shard = data.get('shard', [0])[0]
                self.sockets[shard] = socket
                ready = {
                    'v': 10,
                    'user': self._user('bot'),
                    'guilds': [{'id': str(guild), 'unavailable': True} for guild in self.listed[shard]],
                    'session_id': str(shard),
                    'resume_gateway_url': str(self._gateway_url),
                    'application': {'id': '1', 'flags': 0},
                    'shard': data.get('shard', [0, 1]),
                }
                await self.send(socket, 0, ready, 'READY')
                self.identified.append(shard)
            elif op == 6:
                self.sockets[int(data['session_id'])] = socket
                await self.send(socket, 0, {}, 'RESUMED')
            elif op == 8:
                self.requests.append(data)
        return socket

    async def send(self, socket, op, data=None, event=None):
        await socket.send_str(json.dumps({'op': op, 'd': data, 's': 1 if event else None, 't': event}))

    async def event(self, name, data, shard=0):
        await self.send(self.sockets[shard], 0, data, name)

    async def guild(self, id, members=1, shard=0):
        """GUILD_CREATE, with only the bot itself as a member."""
        self.client._connection.guild_ready_timeout = GUILD_GAP  # From the next guild on
        bot = {'user': self._user('bot'), 'roles': [], 'joined_at': None, 'deaf': False, 'mute': False, 'flags': 0}
        guild = {'id': str(id), 'name': 'guild', 'member_count': members, 'members': [bot], 'large': members >= 250}
        await self.event('GUILD_CREATE', {**guild, 'unavailable': False}, shard)

    async def members(self, request):
        """The answer to a member request."""
        user = {'id': '2', 'username': 'user', 'discriminator': '0', 'avatar': None, 'global_name': None}
        member = {'user': user, 'roles': [], 'joined_at': None, 'deaf': False, 'mute': False, 'flags': 0}
        chunk = {'guild_id': str(request['guild_id']), 'members': [member], 'chunk_index': 0, 'chunk_count': 1}
        await self.event('GUILD_MEMBERS_CHUNK', {**chunk, 'nonce': request['nonce']})

    async def until(self, condition):
        await self._until(condition)

    @contextlib.asynccontextmanager
    async def started(self, client):
        """Records the events of the client in client.events."""
        self.client = client
        client.events = []
        dispatch = client.dispatch

        def record(event, *args):
            client.events.append((event, *(getattr(arg, 'id', arg) for arg in args)))
            dispatch(event, *args)

        client.dispatch = client._connection.dispatch = record
        running = asyncio.create_task(client.start('bot'))
        try:
            shards = client.shard_count or 1
            await self.until(lambda: running.done() or len(self.identified) >= shards)
            yield running
        finally:
            await client.close()
            await asyncio.gather(running, return_exceptions=True)


class ShardedClient(discord.AutoShardedClient):
    async def before_identify_hook(self, shard_id, *, initial=False):
        pass  # The library's own waits for 5 seconds


# The wait for the first guild is long, because a busy machine may take a while from the READY to the guild
OPTIONS = {'intents': discord.Intents.all(), 'guild_ready_timeout': 60}


@pytest.mark.asyncio
async def test_shards_become_ready_when_one_starts_over(monkeypatch):
    async with GuildServer.run(monkeypatch) as server:
        server.listed = {0: [FIRST_SHARD], 1: [OTHER_SHARD]}
        client = ShardedClient(shard_count=2, **OPTIONS)
        async with server.started(client):
            await server.until(lambda: ('shard_connect', 1) in client.events)
            await server.send(server.sockets[0], 9, False)  # The session of shard 0 is invalid
            await server.until(lambda: client.events.count(('shard_connect', 0)) == 2)
            assert server.identified == [0, 1, 0]
            await server.guild(FIRST_SHARD, shard=0)
            await server.guild(OTHER_SHARD, shard=1)
            await server.until(client.is_ready)
            assert ('shard_ready', 0) in client.events and ('shard_ready', 1) in client.events
            assert ('guild_available', FIRST_SHARD) in client.events
            assert ('guild_available', OTHER_SHARD) in client.events


@pytest.mark.asyncio
async def test_guild_that_arrives_late(monkeypatch):
    async with GuildServer.run(monkeypatch) as server:
        server.listed[0] = [1, 2]
        client = discord.Client(**OPTIONS)
        async with server.started(client):
            await server.guild(1, members=300)
            await server.until(lambda: server.requests)
            await asyncio.sleep(1)
            await server.guild(2)
            await server.members(server.requests[0])
            await server.until(client.is_ready)
            assert ('guild_available', 1) in client.events and ('guild_available', 2) in client.events


@pytest.mark.asyncio
async def test_member_request_is_refused_once(monkeypatch):
    """As for a bot that restarts within 30 seconds."""
    async with GuildServer.run(monkeypatch) as server:
        server.listed[0] = [1]
        client = discord.Client(**OPTIONS)
        async with server.started(client):
            await server.guild(1, members=300)
            await server.until(lambda: server.requests)
            meta = {'guild_id': '1', 'nonce': server.requests[0]['nonce']}
            await server.event('RATE_LIMITED', {'opcode': 8, 'retry_after': 0.2, 'meta': meta})
            await server.until(lambda: len(server.requests) == 2)
            await server.members(server.requests[1])
            await server.until(client.is_ready)
            assert client.get_guild(1).get_member(2)


@pytest.mark.asyncio
async def test_connection_is_lost_with_the_member_request(monkeypatch):
    async with GuildServer.run(monkeypatch) as server:
        server.listed[0] = [1]
        client = discord.Client(**OPTIONS)
        async with server.started(client):
            await server.guild(1, members=300)
            await server.until(lambda: server.requests)
            for request in client._connection._chunk_requests.values():
                await server.until(lambda: request.due)
                request.due = 0.0  # As if it had been sent 30 seconds ago
            await server.sockets[0].close(code=4000)
            await server.until(lambda: len(server.requests) == 2)
            assert ('resumed',) in client.events and server.identified == [0]
            await server.members(server.requests[1])
            await server.until(client.is_ready)
            assert client.get_guild(1).get_member(2)


@pytest.mark.asyncio
async def test_guild_that_a_new_session_does_not_list(monkeypatch):
    async with GuildServer.run(monkeypatch) as server:
        server.listed[0] = [1, 2]
        client = ShardedClient(shard_count=1, **OPTIONS)
        async with server.started(client):
            await server.guild(1)
            await server.guild(2)
            await server.until(client.is_ready)
            server.listed[0] = [2]
            await server.send(server.sockets[0], 9, False)
            await server.until(lambda: client.events.count(('shard_connect', 0)) == 2)
            assert [guild.id for guild in client.guilds] == [2]


@pytest.mark.asyncio
@pytest.mark.parametrize('sharded', [False, True])
async def test_close_during_the_start_up(sharded, monkeypatch):
    async with GuildServer.run(monkeypatch) as server:
        server.listed[0] = [1]
        options = {**OPTIONS, 'guild_ready_timeout': GUILD_GAP}
        client = ShardedClient(shard_count=1, **options) if sharded else discord.Client(**options)
        async with server.started(client) as running:
            await server.until(lambda: ('connect',) in client.events)
            await client.close()
            await running
            await asyncio.sleep(1)
            assert not client.is_ready() and ('ready',) not in client.events
