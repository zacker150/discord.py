"""Tries to break proposed_fixes.patch. Skipped on a library without it."""

import asyncio
import itertools

import pytest

from discord.state import ConnectionState
from test_ready_chunking import BIG, ready_client
from world import World, finishes, run, settle

pytestmark = pytest.mark.skipif(not hasattr(ConnectionState, 'stop'), reason='needs proposed_fixes.patch')


def scenario(coro_function):
    """Runs it, and fails if it left an unhandled exception."""

    def test():
        assert run(coro_function()) == []

    test.__name__ = coro_function.__name__
    return test


def chunk(w, guild=1, **kwargs):
    return asyncio.create_task(w.client.get_guild(guild).chunk(**kwargs))


# Sending again


@scenario
async def test_answer_before_resend():
    """The request did arrive. Its answer after the RESUMED counts, and no second request is sent."""
    async with World() as w:
        await ready_client(w, 1)
        task = chunk(w)
        await settle()
        request = w.requests()[0]
        w.connect()
        await w.event('RESUMED', {})
        await asyncio.sleep(5)
        await w.answer(request)
        await asyncio.sleep(60)
        assert len(task.result()) == 3 and w.requests() == [] and w.state._chunk_requests == {}


@scenario
async def test_resend_starts_over():
    """Half an answer came before the connection was lost. The members aren't listed twice."""
    async with World() as w:
        await ready_client(w, 1)
        task = chunk(w)
        await settle()
        old = w.requests()[0]
        await w.answer(old, ids=[1, 2], count=2)
        w.connect()
        await w.event('RESUMED', {})
        await asyncio.sleep(31)
        await w.answer(old, ids=[3], index=1, count=2)  # Too late: it's ignored now.
        await settle()
        assert not task.done()
        await w.answer(w.requests()[0], ids=[1, 2], count=2)
        await w.answer(w.requests()[0], ids=[3], index=1, count=2)
        await settle()
        assert sorted(m.id for m in task.result()) == [1, 2, 3]


@scenario
async def test_sent_on_the_new_connection():
    """A request that was sent on the new connection, before its RESUMED, isn't sent again."""
    async with World() as w:
        await ready_client(w, 1)
        w.connect()
        task = chunk(w)
        await settle()
        await w.event('RESUMED', {})
        await asyncio.sleep(60)
        assert len(w.requests()) == 1
        await w.answer(w.requests()[0])
        assert await finishes(task)


@scenario
async def test_never_twice_in_30_seconds():
    """However often the connection is lost, Discord's limit holds."""
    async with World() as w:
        await ready_client(w, 1)
        chunk(w)
        await settle()
        for _ in range(20):
            w.connect()
            await w.event('RESUMED', {})
            await asyncio.sleep(1.4)  # 28 s in total.
            assert w.requests() == []
        await asyncio.sleep(3)
        assert len(w.requests()) == 1


@scenario
async def test_resend_only_that_shard():
    async with World(shards=2) as w:
        other = 1 << 22
        await w.ready(1, shard=0)
        await w.ready(other, shard=1)
        await w.guild_create(1, members=1, shard=0)
        await w.guild_create(other, members=1, shard=1)
        await asyncio.sleep(10)
        chunk(w), chunk(w, other)
        await settle()
        w.connect(0)
        await w.event('RESUMED', {}, shard=0)
        await asyncio.sleep(60)
        assert len(w.requests(0)) == 1 and len(w.requests(1)) == 1


@scenario
async def test_blocked_send_moves_to_the_new_connection():
    """The rate limiter of the old connection held the send back when the connection was lost."""
    async with World() as w:
        await ready_client(w, 1)
        w.use_up_rate_limit()
        task = chunk(w)
        await settle()
        await w.ws[0].close()
        w.connect()
        await w.event('RESUMED', {})
        await settle()
        assert len(w.requests()) == 1
        await w.answer(w.requests()[0])
        assert await finishes(task)


@scenario
async def test_resend_fails():
    """The connection is down when the request is due again. The caller gets the error, and the next call works."""
    async with World() as w:
        await ready_client(w, 1)
        task = chunk(w)
        await settle()
        await w.rate_limited(w.requests()[0], 10)
        w.ws[0].socket.broken = True
        assert await finishes(task) and isinstance(task.exception(), ConnectionResetError)
        w.connect()
        task = chunk(w)
        await settle()
        await w.answer(w.requests()[0])
        assert await finishes(task) and len(task.result()) == 3


@pytest.mark.parametrize('change', ['opcode', 'nonce', 'no nonce', 'guild', 'twice', 'query'])
def test_rate_limited_details(change):
    async def main():
        async with World() as w:
            await ready_client(w, 1)
            guild = w.client.get_guild(1)
            task = asyncio.create_task(guild.query_members('a') if change == 'query' else guild.chunk())
            await settle()
            nonce = w.requests()[0]['nonce']
            data = {'opcode': 8, 'retry_after': 5.0, 'meta': {'guild_id': '1', 'nonce': nonce}}
            again = 1
            if change == 'opcode':
                data.update(opcode=4, meta={})
                again = 0
            elif change == 'nonce':
                data['meta']['nonce'] = 'another'
                again = 0
            elif change == 'no nonce':
                del data['meta']['nonce']
            elif change == 'guild':
                data['meta']['guild_id'] = '7'
                again = 0
            elif change == 'twice':
                await w.event('RATE_LIMITED', data)
            else:
                again = 0
            await w.event('RATE_LIMITED', data)
            await asyncio.sleep(10)
            assert len(w.requests()) == 1 + again
            if change == 'query':
                with pytest.raises(asyncio.TimeoutError):
                    await task
            else:
                await w.answer(w.requests()[-1])
                assert await finishes(task)

    assert run(main()) == []


# Cancellation and errors


@pytest.mark.parametrize('drain', [0, 1])
def test_cancel_anywhere(drain):
    """The first caller is cancelled at every possible moment. The second one always gets its answer."""

    async def main(ticks):
        async with World() as w:
            await ready_client(w, 1)

            async def slow(_):
                for _ in range(5 * drain):
                    await asyncio.sleep(0)

            w.ws[0].socket.on_send = slow
            first, second = chunk(w), chunk(w)
            await settle(ticks)
            first.cancel()
            await settle()
            for request in w.requests():
                await w.answer(request)
            await settle()
            assert len(second.result()) == 3 and w.state._chunk_requests == {}
            assert w.client.get_guild(1).get_member(3) is not None

    for ticks in range(15):
        assert run(main(ticks)) == []


@pytest.mark.parametrize('kind', ['close', 'ready', 'removed'])
def test_end_anywhere(kind):
    """Something ends all requests at every possible moment. Nobody hangs, and nothing is left behind."""

    async def main(ticks):
        async with World() as w:
            await ready_client(w, 1)
            w.ws[0].socket.on_send = lambda _: asyncio.sleep(0.001)
            guild = w.client.get_guild(1)
            tasks = [chunk(w), chunk(w), asyncio.create_task(guild.query_members('a'))]
            await settle(ticks)
            await {'close': w.client.close, 'ready': w.ready, 'removed': lambda: w.guild_gone(1)}[kind]()
            done, pending = await asyncio.wait(tasks, timeout=29)
            for task in done:
                assert isinstance(task.exception(), (type(None), ConnectionResetError))
            assert not pending and w.state._chunk_requests == {}

    for ticks in range(1, 13):
        assert run(main(ticks)) == []


@scenario
async def test_everybody_gets_the_error():
    async with World() as w:
        await ready_client(w, 1)
        w.ws[0].socket.broken = True
        tasks = [chunk(w) for _ in range(3)]
        await settle()
        assert [type(t.exception()).__name__ for t in tasks] == ['ClientConnectionResetError'] * 3


@scenario
async def test_no_timeout_zero_loop():
    """guild_ready_timeout=0 is allowed. A waiting guild must be taken without another wait_for."""
    async with World(guild_ready_timeout=0) as w:
        await w.ready(1, 2)
        await w.guild_create(1, members=1)
        await w.guild_create(2, members=1)
        await asyncio.sleep(1)
        assert w.count('guild_available', 1) == 1 and w.count('guild_available', 2) == 1 and w.client.is_ready()


# User code that reacts to events


@pytest.mark.parametrize('event', ['ready', 'guild_available', 'guild_join', 'guild_remove', 'connect'])
@pytest.mark.parametrize('action', ['chunk', 'query', 'close', 'leave'])
def test_handlers(event, action):
    """A handler calls back into the library. The client gets ready or closes, and every call ends."""

    async def main():
        async with World() as w:
            calls = []

            async def act(guild):
                if action == 'close':
                    await w.client.close()
                elif action == 'leave':
                    if w.state._get_guild(guild.id):
                        await w.guild_gone(guild.id)
                elif action == 'chunk':
                    await guild.chunk()
                else:
                    try:
                        await guild.query_members('a')
                    except asyncio.TimeoutError:
                        pass

            async def handler(*args):
                calls.append(asyncio.current_task())
                await act(args[0] if args else w.client.get_guild(1))

            setattr(w.client, f'on_{event}', handler)

            async def discord():
                answered = 0
                for _ in itertools.count():
                    await asyncio.sleep(0.5)
                    for request in w.requests()[answered:]:
                        answered += 1
                        await w.answer(request)

            answers = asyncio.create_task(discord())
            await w.ready(1, 2)
            await settle()
            await w.guild_create(1, members=BIG)
            if not w.client.is_closed():
                await w.guild_create(7, members=BIG, available=False)
            await asyncio.sleep(4)
            if not w.client.is_closed():
                await w.guild_create(2, members=BIG)
                await w.guild_create(8, members=BIG, available=False)
                await w.guild_gone(1)
            await asyncio.sleep(60)
            answers.cancel()
            assert calls and all(task.done() and task.exception() is None for task in calls)
            assert w.client.is_ready() != w.client.is_closed()
            assert w.client.is_closed() == (action == 'close')
            assert w.state._chunk_requests == {}

    unhandled = run(main())
    # Without the gateway fixes, a handler can't be started once close() has removed the client's loop.
    assert [u for u in unhandled if 'create_task' not in u] == []


@scenario
async def test_overridden_close():
    """A subclass that asks for members in close() before it calls the library's close()."""
    async with World() as w:
        await ready_client(w, 1)
        close = w.client.close
        guild = w.client.get_guild(1)

        async def overridden():
            waiting = asyncio.create_task(guild.chunk())
            await settle()
            await close()
            await waiting

        w.client.close = overridden
        assert await finishes(asyncio.create_task(w.client.close()), 5)


@scenario
async def test_chunk_after_close():
    async with World() as w:
        await ready_client(w, 1)
        await w.client.close()
        task = chunk(w)
        assert await finishes(task) and isinstance(task.exception(), ConnectionResetError)
        assert w.state._chunk_requests == {}


@scenario
async def test_reopened_client_works():
    for shards in (None, 1):
        async with World(shards=shards) as w:
            await ready_client(w, 1)
            await w.ready(1)
            await settle()
            await w.reopen()
            await w.ready(1)
            await w.guild_create(1, members=BIG)
            await settle()
            await w.answer(w.requests()[0])
            await asyncio.sleep(10)
            assert w.client.is_ready() and w.events.count(('ready',)) == 1 and w.count('guild_available', 1) == 1


@scenario
async def test_chunk_between_close_and_clear():
    """The send limit holds a request that was made after close(). clear() ends it."""
    async with World() as w:
        await ready_client(w, 1)
        await w.client.close()
        w.use_up_rate_limit()
        task = chunk(w)
        await settle()
        w.client.clear()
        assert await finishes(task, 1) and w.state._chunk_requests == {}
