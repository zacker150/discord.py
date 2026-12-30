"""Member requests: Guild.chunk, Guild.query_members and the library's own, when sends fail and answers don't come."""

from __future__ import annotations

import asyncio

import pytest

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


@pytest.mark.parametrize('kind', ['chunk', 'query'])
@scenario
async def test_request_ends_during_its_send(kind):
    """A READY ends the request while the rate limiter holds its send."""
    async with World() as w:
        await w.log_in(1)
        guild = w.client.get_guild(1)
        w.use_up_rate_limit()
        task = asyncio.create_task(guild.chunk() if kind == 'chunk' else guild.query_members('a'))
        await settle()
        await w.log_in(1)
        assert w.state._chunk_requests == {}
        await asyncio.sleep(60 - 10 + 29)  # The send is let go after 60 s. query_members then waits for 30 s.
        assert task.done()


@pytest.mark.parametrize('kind', ['chunk', 'query'])
@scenario
async def test_answer_comes_before_the_send_returns(kind):
    """The socket's write buffer is full, so send_str() waits although the message is on its way."""
    async with World() as w:
        await w.log_in(1)
        guild = w.client.get_guild(1)
        w.ws[0].socket.on_send = lambda message: asyncio.sleep(1)
        task = asyncio.create_task(guild.chunk() if kind == 'chunk' else guild.query_members('a'))
        await settle()
        await w.answer(w.requests()[0])
        await asyncio.sleep(10)
        assert len(task.result()) == 3
