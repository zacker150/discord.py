"""How the client becomes ready: READY, the guilds that follow, their events, on_ready, and close() at any moment."""

from __future__ import annotations

import asyncio

import pytest

from fake_gateway import World, scenario, settle

BIG = 300  # Members. The guild is large, so the library asks for them.
OTHER_SHARD = 1 << 22  # A guild of shard 1 if there are two shards.
either_client = pytest.mark.parametrize('shards', [None, 1])  # Client and AutoShardedClient


@scenario
async def test_other_shards_go_on_when_one_starts_over():
    """Shard 0 gets a second READY while shard 1 still loads."""
    async with World(shards=2) as w:
        await w.ready(1, shard=0)
        await w.ready(OTHER_SHARD, shard=1)
        await settle()
        await w.ready(1, shard=0)
        await w.guild_create(1, members=1, shard=0)
        await w.guild_create(OTHER_SHARD, members=1, shard=1)
        await asyncio.sleep(60)
        assert w.client.is_ready() and w.count('ready') == 1
        assert w.count('shard_ready', 0) == 1 and w.count('shard_ready', 1) == 1
        assert w.count('guild_available', OTHER_SHARD) == 1


@either_client
@scenario
async def test_guild_arrives_while_another_one_loads(shards):
    async with World(shards=shards) as w:
        await w.ready(1, 2)
        await w.guild_create(1, members=BIG)
        await asyncio.sleep(3)  # After 2 s without a guild, the ready task only waits for the members.
        await w.guild_create(2, members=1)
        assert w.count('guild_available', 2) == 1
        await w.answer(w.requests()[0])
        await asyncio.sleep(60)
        assert w.count('ready') == 1
        assert w.count('guild_available', 1) == 1 and w.count('guild_available', 2) == 1


def _step(coro):
    with pytest.raises(StopIteration):
        coro.send(None)


@either_client
@scenario
async def test_guild_arrives_as_the_timer_fires(shards):
    """In the iteration of the event loop in which the 2 seconds are over."""
    async with World(shards=shards) as w:
        await w.ready(1)
        await settle()
        loop = asyncio.get_running_loop()
        # This runs just before the ready task's own timer
        timer = min(handle.when() for handle in loop._scheduled if not handle._cancelled)
        loop.call_at(timer - 1e-9, _step, w.guild_create(1, members=1))
        await asyncio.sleep(60)
        assert w.count('ready') == 1
        assert w.count('guild_available', 1) == 1


@either_client
@scenario
async def test_guild_ready_timeout_of_zero(shards):
    async with World(shards=shards, guild_ready_timeout=0) as w:
        await w.ready(1, 2)
        await w.guild_create(1, members=1)
        await w.guild_create(2, members=1)
        await asyncio.sleep(1)
        assert w.count('guild_available', 1) == 1 and w.count('guild_available', 2) == 1 and w.client.is_ready()


@either_client
@scenario
async def test_ready_although_requests_fail(shards):
    """The connection breaks as members are requested, then the session is resumed: no new READY comes."""
    async with World(shards=shards) as w:
        await w.ready(1, 2, 3)
        await settle()
        w.ws[0].socket.broken = True
        await w.guild_create(1, members=BIG)
        await w.guild_create(3, members=BIG)
        await asyncio.sleep(1)
        w.connect()
        await w.resumed()
        await w.guild_create(2, members=1)
        await settle()
        for request in w.requests():
            await w.answer(request)
        await asyncio.sleep(60)
        assert w.client.is_ready() and w.count('ready') == 1
        for guild in (1, 2, 3):
            assert w.count('guild_available', guild) == 1
        assert w.client.get_guild(1).get_member(3) and w.client.get_guild(3).get_member(3)
        assert w.state._chunk_requests == {}


@either_client
@scenario
async def test_members_arrive_after_a_long_outage(shards):
    """Nearly the same, but the client is ready before the connection is back."""
    async with World(shards=shards) as w:
        await w.ready(*range(1, 6))
        await settle()
        w.ws[0].socket.broken = True
        for guild in range(1, 6):
            await w.guild_create(guild, members=BIG)
        await asyncio.sleep(600)
        assert w.client.is_ready() and w.count('guild_available', 5) == 1
        w.connect()
        await w.resumed()
        await settle()
        assert len(w.requests()) == 5
        for request in w.requests():
            await w.answer(request)
        assert all(guild.get_member(3) for guild in w.client.guilds)
        await asyncio.sleep(600)
        assert len(w.requests()) == 5 and w.state._chunk_requests == {}


@scenario
async def test_joined_guild_whose_request_fails():
    """The bot joins a guild after on_ready, and the member request can't be sent."""
    async with World() as w:
        await w.log_in()
        w.ws[0].socket.broken = True
        await w.guild_create(7, members=BIG, available=False)
        await asyncio.sleep(600)
        assert w.count('guild_join', 7) == 1
        w.connect()
        await w.resumed()
        await settle()
        await w.answer(w.requests()[0])
        assert w.client.get_guild(7).get_member(3)
