"""Member requests: Guild.chunk, Guild.query_members and the library's own, when sends fail and answers don't come."""

from __future__ import annotations

import asyncio

import pytest

from fake_gateway import World, finishes, run, scenario, settle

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


@scenario
async def test_chunk_after_a_failed_send():
    async with World() as w:
        await w.log_in(1)
        w.ws[0].socket.broken = True
        first = w.chunk()
        assert await finishes(first) and isinstance(first.exception(), ConnectionResetError)
        w.connect()
        await w.resumed()
        second = w.chunk()
        await settle()
        await w.answer(w.requests()[0])
        assert await finishes(second) and len(second.result()) == 3


@scenario
async def test_first_caller_gives_up_before_the_send():
    """The rate limiter holds the send. The second caller still waits for it."""
    async with World() as w:
        await w.log_in(1)
        w.use_up_rate_limit()
        first = asyncio.create_task(asyncio.wait_for(w.client.get_guild(1).chunk(), 5))
        await settle()
        second = w.chunk()
        await asyncio.sleep(120)
        assert isinstance(first.exception(), asyncio.TimeoutError)
        await w.answer(w.requests()[0])
        assert await finishes(second) and len(second.result()) == 3


@pytest.mark.parametrize('drain', [0, 5])
def test_first_caller_is_cancelled_at_any_moment(drain):
    async def main(ticks):
        async with World() as w:
            await w.log_in(1)
            w.ws[0].socket.on_send = lambda message: settle(drain)
            first, second = w.chunk(), w.chunk()
            await settle(ticks)
            first.cancel()
            await settle()
            for request in w.requests():
                await w.answer(request)
            await settle()
            assert len(second.result()) == 3 and w.state._chunk_requests == {}
            assert w.client.get_guild(1).get_member(3)

    for ticks in range(15):
        assert run(main(ticks)) == []


def test_caller_is_cancelled_as_the_send_fails():
    async def main(ticks):
        async with World() as w:
            await w.log_in(1)
            w.ws[0].socket.broken = True
            task = w.chunk()
            await settle(ticks)
            task.cancel()
            await settle()
            assert w.state._chunk_requests == {}

    for ticks in range(10):
        assert run(main(ticks)) == []


@scenario
async def test_every_caller_gets_the_error():
    async with World() as w:
        await w.log_in(1)
        w.ws[0].socket.broken = True
        tasks = [w.chunk() for _ in range(3)]
        await settle()
        assert [type(task.exception()) for task in tasks] == [type(tasks[0].exception())] * 3
        assert isinstance(tasks[0].exception(), ConnectionResetError)


@pytest.mark.parametrize('shards', [None, 1])
@scenario
async def test_start_up_waits_for_the_rate_limit(shards):
    """The 5 seconds for each guild start when its request is sent. They would be over before that."""
    async with World(shards=shards) as w:
        await w.ready(1, 2)
        w.use_up_rate_limit()
        for guild in (1, 2):
            await w.guild_create(guild, members=BIG)
        await asyncio.sleep(58)
        assert w.requests() == [] and w.count('ready') == 0
        await asyncio.sleep(3)
        for request in w.requests():
            await w.answer(request)
        assert w.count('guild_available', 1) == 0
        await asyncio.sleep(3)
        assert w.count('guild_available', 1) == 1 and w.count('guild_available', 2) == 1 and w.client.is_ready()
