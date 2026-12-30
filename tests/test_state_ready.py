"""How the client becomes ready: READY, the guilds that follow, their events, on_ready, and close() at any moment."""

from __future__ import annotations

import asyncio

import pytest

from fakes.clock import fake_clock, settle
from state_world import BIG, OTHER_SHARD, World, guild

either_client = pytest.mark.parametrize('shards', [None, 1])  # Client and AutoShardedClient


@fake_clock
async def test_other_shards_go_on_when_one_starts_over():
    """Shard 0 gets a second READY while shard 1 still loads."""
    async with World(1, OTHER_SHARD, shards=2, guild_ready_timeout=20) as w:
        await w.new_session(0)
        await w.up(1, OTHER_SHARD)
        await asyncio.sleep(60)
        assert w.client.is_ready() and w.count('ready') == 1
        assert w.count('shard_ready', 0) == 1 and w.count('shard_ready', 1) == 1
        assert w.count('guild_available', OTHER_SHARD) == 1


@either_client
@fake_clock
async def test_guild_arrives_while_another_one_loads(shards):
    async with World(1, 2, shards=shards) as w:
        await w.up(1, members=BIG)
        await asyncio.sleep(3)  # After 2 s without a guild, the ready task only waits for the members.
        await w.up(2)
        assert w.count('guild_available', 2) == 1
        await w.answer(w.requests()[0])
        await asyncio.sleep(60)
        assert w.count('ready') == 1
        assert w.count('guild_available', 1) == 1 and w.count('guild_available', 2) == 1


@either_client
@fake_clock
async def test_guild_arrives_as_the_timer_fires(shards):
    """In the iteration of the event loop in which the 2 seconds are over."""
    async with World(1, shards=shards) as w:
        await settle()
        loop = asyncio.get_running_loop()
        w.gateway.available(guild(1))
        timer = min(handle.when() for handle in loop._scheduled if not handle._cancelled)
        assert timer == pytest.approx(2)  # The ready task's own
        loop.late = 1e-6  # So both run in the same iteration, this one first
        loop.call_at(timer - 1e-9, w.arrive_now)
        await asyncio.sleep(60)
        assert w.count('ready') == 1
        assert w.count('guild_available', 1) == 1


@either_client
@fake_clock
async def test_guild_ready_timeout_of_zero(shards):
    """The guilds come right behind the READY."""
    async with World(1, 2, shards=shards, manual=False, guild_ready_timeout=0) as w:
        await asyncio.sleep(1)
        assert w.count('guild_available', 1) == 1 and w.count('guild_available', 2) == 1 and w.client.is_ready()


@either_client
@fake_clock
async def test_ready_although_requests_fail(shards):
    """The connection breaks as members are requested, then the session is resumed: no new READY comes."""
    async with World(1, 2, 3, shards=shards) as w:
        w.behave(broken=True)
        await w.up(1, 3, members=BIG)
        await asyncio.sleep(1)
        await w.reconnect()
        await w.up(2)
        for request in w.requests():
            await w.answer(request)
        await asyncio.sleep(60)
        assert w.client.is_ready() and w.count('ready') == 1
        for id in (1, 2, 3):
            assert w.count('guild_available', id) == 1
        assert w.client.get_guild(1).get_member(3) and w.client.get_guild(3).get_member(3)
        assert w.state._chunk_requests == {}


@either_client
@fake_clock
async def test_members_arrive_after_a_long_outage(shards):
    """Nearly the same, but the client is ready before the connection is back."""
    async with World(*range(1, 6), shards=shards) as w:
        w.behave(broken=True)
        await w.up(*range(1, 6), members=BIG)
        await asyncio.sleep(600)
        assert w.client.is_ready() and w.count('guild_available', 5) == 1
        await w.reconnect()
        await settle()
        assert len(w.requests()) == 5
        for request in w.requests():
            await w.answer(request)
        assert all(guild.get_member(3) for guild in w.client.guilds)
        await asyncio.sleep(600)
        assert len(w.requests()) == 5 and w.state._chunk_requests == {}


@fake_clock
async def test_joined_guild_whose_request_fails():
    """The bot joins a guild after on_ready, and the member request can't be sent."""
    async with World() as w:
        await w.log_in()
        w.behave(broken=True)
        await w.join(7, BIG)
        await asyncio.sleep(600)
        assert w.count('guild_join', 7) == 1
        await w.reconnect()
        await settle()
        await w.answer(w.requests()[0])
        assert w.client.get_guild(7).get_member(3)
