"""Clients that log in to the fake Discord of tests/fakes on 127.0.0.1, and load their guilds."""

from __future__ import annotations

import asyncio
import contextlib

import pytest

from fakes import clock, http
from fakes.clock import until
from state_world import BIG, OTHER_SHARD, World

GUILD_GAP = 0.5  # After this long without another guild, the client is ready
MILLION = 1_000_000  # Members. The library waits 100 seconds for them.


class Online(World):
    """The same as World, but in real time, on real sockets, and with a login over HTTP."""

    def __init__(self, *guilds, **options):
        # The wait for the first guild is long, because a busy machine may take a while from the READY to the guild
        super().__init__(*guilds, **{'guild_ready_timeout': 60, **options})
        self.client.before_identify_hook = self.before_identify_hook

    async def before_identify_hook(self, shard_id, *, initial=False):
        if not initial:
            clock.skip(5)  # The library's own hook waits that long

    @contextlib.asynccontextmanager
    async def _run(self):
        async with self.server, http.server(http.Rest(gateways=[self.gateway])):
            async with self.server.running(self.client, login=False) as self.task:
                await self.until(lambda: self.seen['connect'] == (self.shards or 1))
                yield self

    async def until(self, condition):
        await asyncio.wait_for(until(condition), 10)

    async def flush(self):
        for wire in self.server.wires:
            if not wire.closed:
                await asyncio.wait_for(wire.seen(), 10)

    async def up(self, *guilds, **options):
        self.state.guild_ready_timeout = GUILD_GAP  # From the next guild on
        await super().up(*guilds, **options)


@pytest.mark.asyncio
async def test_shards_become_ready_when_one_starts_over():
    async with Online(1, OTHER_SHARD, shards=2) as w:
        await w.new_session(0)
        assert [session.shard for session in w.gateway.sessions.values()] == [0, 1, 0]
        await w.up(1)
        await w.up(OTHER_SHARD)
        await w.until(w.client.is_ready)
        assert w.count('shard_ready', 0) == w.count('shard_ready', 1) == 1
        assert w.count('guild_available', 1) == w.count('guild_available', OTHER_SHARD) == 1


@pytest.mark.asyncio
async def test_guild_that_arrives_late():
    async with Online(1, 2) as w:
        await w.up(1, members=BIG)
        await w.until(w.requests)
        await asyncio.sleep(1)
        await w.up(2)
        await w.answer(w.requests()[0])
        await w.until(w.client.is_ready)
        assert w.count('guild_available', 1) == w.count('guild_available', 2) == 1


@pytest.mark.asyncio
async def test_member_request_is_refused_once():
    """As for a bot that restarts within 30 seconds."""
    async with Online(1) as w:
        await w.up(1, members=BIG)
        await w.until(w.requests)
        await w.rate_limited(w.requests()[0], 0.2)
        await w.until(lambda: len(w.requests()) == 2)
        await w.answer(w.requests()[1])
        await w.until(w.client.is_ready)
        assert w.client.get_guild(1).get_member(2)


@pytest.mark.asyncio
async def test_connection_is_lost_with_the_member_request():
    async with Online(1) as w:
        await w.up(1, members=MILLION)
        await w.until(w.requests)
        await w.flush()  # The client has sent the request, and goes on
        clock.skip(30)
        w.wire().conn.close(4000)
        await w.server.flush()
        await w.until(lambda: w.seen['resumed'] == 1 and w.requests())
        assert len(w.requests()) == 1 and len(w.gateway.sessions) == 1
        await w.answer(w.requests()[0])
        await w.until(w.client.is_ready)
        assert w.client.get_guild(1).get_member(2)


@pytest.mark.asyncio
async def test_guild_that_a_new_session_does_not_list():
    async with Online(1, 2, shards=1) as w:
        await w.up(1)
        await w.up(2)
        await w.until(w.client.is_ready)
        del w.gateway.guilds['1']  # The event is lost
        await w.new_session()
        assert [guild.id for guild in w.client.guilds] == [2]


@pytest.mark.asyncio
@pytest.mark.parametrize('shards', [None, 1])
async def test_close_during_the_start_up(shards):
    async with Online(1, shards=shards, guild_ready_timeout=GUILD_GAP) as w:
        await w.client.close()
        await w.task
        await asyncio.sleep(1)
        assert not w.client.is_ready() and w.count('ready') == 0
