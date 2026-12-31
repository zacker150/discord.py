"""Member requests: Guild.chunk, Guild.query_members and the library's own, when sends fail and answers don't come."""

from __future__ import annotations

import asyncio

import pytest

from fakes import clock
from fakes.clock import fake_clock, settle
from state_world import BIG, World, finishes, turns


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


@fake_clock
async def test_chunk_after_a_failed_send():
    async with World(1) as w:
        await w.log_in()
        w.behave(broken=True)
        first = w.chunk()
        assert await finishes(first) and isinstance(first.exception(), ConnectionResetError)
        await w.reconnect()
        second = w.chunk()
        await settle()
        await w.answer(w.requests()[0])
        assert await finishes(second) and len(second.result()) == 3


@fake_clock
async def test_first_caller_gives_up_before_the_send():
    """The rate limiter holds the send. The second caller still waits for it."""
    async with World(1) as w:
        await w.log_in()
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
        async with World(1) as w:
            await w.log_in()
            w.slow_sends(lambda: turns(drain))
            first, second = w.chunk(), w.chunk()
            await turns(ticks)
            first.cancel()
            await settle()
            for request in w.requests():
                await w.answer(request)
            assert len(second.result()) == 3 and w.state._chunk_requests == {}
            assert w.client.get_guild(1).get_member(3)

    for ticks in range(15):
        clock.run(main(ticks))


def test_caller_is_cancelled_as_the_send_fails():
    async def main(ticks):
        async with World(1) as w:
            await w.log_in()
            w.behave(broken=True)
            task = w.chunk()
            await turns(ticks)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await settle()
            assert w.state._chunk_requests == {}

    for ticks in range(10):
        clock.run(main(ticks))


@fake_clock
async def test_every_caller_gets_the_error():
    async with World(1) as w:
        await w.log_in()
        w.behave(broken=True)
        tasks = [w.chunk() for _ in range(3)]
        await settle()
        assert [task.done() for task in tasks] == [True] * 3
        assert all(isinstance(task.exception(), ConnectionResetError) for task in tasks)


@pytest.mark.parametrize('shards', [None, 1])
@fake_clock
async def test_start_up_waits_for_the_rate_limit(shards):
    """The 5 seconds for each guild start when its request is sent. They would be over before that."""
    async with World(1, 2, shards=shards) as w:
        w.use_up_rate_limit()
        await w.up(1, 2, members=BIG)
        await asyncio.sleep(58)
        assert w.requests() == [] and w.count('ready') == 0
        await asyncio.sleep(3)
        for request in w.requests():
            await w.answer(request)
        assert w.count('guild_available', 1) == 0
        await asyncio.sleep(3)
        assert w.count('guild_available', 1) == 1 and w.count('guild_available', 2) == 1 and w.client.is_ready()
