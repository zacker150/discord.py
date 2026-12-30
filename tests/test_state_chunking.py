"""Member requests: Guild.chunk, Guild.query_members and the library's own, when sends fail and answers don't come."""

from __future__ import annotations

import asyncio

from fake_gateway import World, finishes, scenario, settle

BIG = 300  # Members. The guild is large, so the library asks for them.


@scenario
async def test_new_session_ends_old_requests():
    """A shard gets a new session after on_ready, while chunk() waits."""
    async with World(shards=1) as w:
        await w.log_in(1)
        task = w.chunk()
        await settle()
        w.connect()
        await w.log_in(1)
        assert await finishes(task)


@scenario
async def test_new_session_requests_members():
    """The same. The members of the guild are requested in the new session."""
    async with World(shards=1) as w:
        await w.log_in(1)
        w.chunk()
        await settle()
        w.connect()
        await w.ready(1)
        await w.guild_create(1, members=BIG)
        await settle()
        assert len(w.requests()) == 1
