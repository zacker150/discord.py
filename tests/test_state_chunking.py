"""Member requests: Guild.chunk, Guild.query_members and the library's own, when sends fail and answers don't come."""

from __future__ import annotations

import asyncio

import pytest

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


@pytest.mark.parametrize('kind', ['chunk', 'query'])
@fake_clock
async def test_request_ends_during_its_send(kind):
    """A READY ends the request while the write buffer is full. The send returns after that."""
    async with World(1) as w:
        await w.log_in()
        w.slow_sends(lambda: asyncio.sleep(30))
        guild = w.client.get_guild(1)
        task = asyncio.create_task(guild.chunk() if kind == 'chunk' else guild.query_members('a'))
        await settle()
        assert len(w.requests()) == 1
        await w.new_session()
        await w.log_in()
        assert w.state._chunk_requests == {}
        await asyncio.sleep(16)  # query_members would then wait for 30 s
        assert task.done()


@pytest.mark.parametrize('kind', ['chunk', 'query'])
@fake_clock
async def test_answer_comes_before_the_send_returns(kind):
    """The write buffer is full, so the send waits although the message is on its way."""
    async with World(1) as w:
        await w.log_in()
        w.slow_sends(lambda: asyncio.sleep(1))
        guild = w.client.get_guild(1)
        task = asyncio.create_task(guild.chunk() if kind == 'chunk' else guild.query_members('a'))
        await settle()
        await w.answer(w.requests()[0])
        await asyncio.sleep(10)
        assert len(task.result()) == 3
