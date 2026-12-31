"""Member requests: Guild.chunk, Guild.query_members and the library's own, when sends fail and answers don't come."""

from __future__ import annotations


from fakes.clock import fake_clock, settle
from state_world import BIG, World, finishes


@fake_clock
async def test_new_session_ends_old_requests():
    """A shard gets a new session after on_ready, while chunk() waits."""
    async with World(1, shards=1) as w:
        await w.log_in()
        task = w.chunk()
        await settle()
        await w.new_session()
        await w.log_in()
        assert await finishes(task)


@fake_clock
async def test_new_session_requests_members():
    """The same. The members of the guild are requested in the new session."""
    async with World(1, shards=1) as w:
        await w.log_in()
        w.chunk()
        await settle()
        await w.new_session()
        await w.up(1, members=BIG)
        assert len(w.requests()) == 1
