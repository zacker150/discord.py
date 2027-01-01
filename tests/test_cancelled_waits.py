"""Whoever is cancelled while the library waits for something with a time limit stops, whenever the cancellation comes.

Before Python 3.12, asyncio.wait_for() runs a coroutine in a task of its own. It loses a cancellation that comes in the moment
after that task has ended, and it can drop the error of that task.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import sys
from unittest import mock

import pytest

import discord
from discord import utils
from discord.gateway import DiscordWebSocket
from fakes.clock import fake_clock, settle
from state_world import World, finishes, member, turns

both_clients = pytest.mark.parametrize('shards', [None, 1])


@contextlib.contextmanager
def cancel_as_it_connects(task, error=None, later=False):
    """Cancel task() in the moment after the next attempt to connect has ended, maybe with an error, or one step later."""
    from_client = DiscordWebSocket.from_client

    async def connect(*args, **options):
        patch.stop()
        loop = asyncio.get_running_loop()
        try:
            ws = await from_client(*args, **options)
            if error is not None:
                await ws.close()
                raise error
            return ws
        finally:
            if later:
                loop.call_soon(lambda: loop.call_soon(task().cancel))
            else:
                loop.call_soon(task().cancel)

    patch = mock.patch.object(DiscordWebSocket, 'from_client', connect)
    patch.start()
    try:
        yield
    finally:
        patch.stop()  # If there was no attempt


def open_wires(w):
    return [wire for wire in w.server.wires if not wire.closed]


@pytest.mark.parametrize(
    'error', [None, OSError('no network'), TypeError('a bug in a hook')], ids=['connects', 'fails', 'bug']
)
@pytest.mark.parametrize('launch', [True, False])
@pytest.mark.parametrize('later', [False, True])
@both_clients
@fake_clock
async def test_start_is_cancelled_as_it_connects(shards, later, launch, error, caplog):
    """As run() does on Ctrl+C. The client went on, and nothing but another Ctrl+C ended it."""
    with pytest.raises((asyncio.CancelledError, TypeError) if isinstance(error, TypeError) else asyncio.CancelledError):
        async with World(1, shards=shards) as w:
            await w.log_in()
            if launch:
                await w.client.close()
                await w.task
                w.client.clear()
                await asyncio.sleep(6)
            with cancel_as_it_connects(lambda: w.task, error, later):
                if launch:
                    w.task = asyncio.create_task(w.client.start(w.gateway.token))
                else:
                    await w.wire().abort()
                assert await finishes(w.task, 20)
            await w.client.close()
            assert not open_wires(w)
            logged = [record.exc_info[1] for record in caplog.records if record.exc_info]
            if isinstance(error, TypeError):
                # The caller gets the bug, or it is in the log. Since Python 3.12 the cancellation can come as the client already
                # closes because of it, and then nobody hears of it
                assert error in logged or sys.version_info >= (3, 12) if w.task.cancelled() else w.task.exception() is error
            else:
                assert w.task.cancelled() and not [record for record in caplog.records if record.name == 'discord.utils']
            await w.task


@fake_clock
async def test_connect_of_a_shard_is_cancelled_as_it_connects():
    """Only the caller gives up. The shard has one connection in the end."""
    async with World(1, shards=1) as w:
        await w.log_in()
        shard = w.client.get_shard(0)
        await shard.disconnect()
        await asyncio.sleep(6)

        async def call():
            await shard.connect()
            await asyncio.sleep(1)

        with cancel_as_it_connects(lambda: task):
            task = asyncio.create_task(call())
            assert await finishes(task, 50) and task.cancelled()
        await asyncio.sleep(50)
        assert not shard.is_closed() and len(open_wires(w)) == 1


@both_clients
@fake_clock
async def test_client_is_closed_while_it_connects(shards, caplog):
    """The connection has no first message yet. asyncio logged that nobody had asked for the error of the attempt."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        w.next(hold={10})
        wires = len(w.server.wires)
        await w.wire().abort()
        await w.until(lambda: len(w.server.wires) > wires)
        await w.client.close()
    assert not [record for record in caplog.records if record.name == 'discord.utils']


@pytest.mark.parametrize('result', ['event', 'error'])
@fake_clock
async def test_wait_for_is_cancelled_as_its_event_arrives(result):
    async with World(1) as w:
        await w.log_in()
        errors = [ValueError('a bug in the check')] if result == 'error' else []

        def check():
            if errors:
                raise errors[0]
            return True

        task = asyncio.create_task(w.client.wait_for('thing', check=check, timeout=60))
        await settle()
        w.client.dispatch('thing')
        task.cancel()
        assert await finishes(task, 1) and task.cancelled()


@fake_clock
async def test_query_members_is_cancelled_as_the_answer_arrives():
    async with World(1) as w:
        await w.log_in()
        task = asyncio.create_task(w.client.get_guild(1).query_members('u'))
        await settle()
        (request,) = w.requests()
        data = {'guild_id': '1', 'nonce': request['nonce'], 'members': [member(1)], 'chunk_index': 0, 'chunk_count': 1}
        w.handle({'op': 0, 't': 'GUILD_MEMBERS_CHUNK', 's': w.ws().sequence + 1, 'd': data})
        task.cancel()
        assert await finishes(task, 1) and task.cancelled()


@pytest.mark.parametrize('first', ['limit', 'cancellation'])
@fake_clock
async def test_wait_for_is_cancelled_as_its_time_is_over(first):
    async with World(1) as w:
        await w.log_in()
        loop = asyncio.get_running_loop()
        end = loop.time() + 5
        cancel = lambda: loop.call_at(end, lambda: task.cancel())
        if first == 'cancellation':
            cancel()
        task = asyncio.create_task(w.client.wait_for('thing', timeout=5))
        await settle()
        if first == 'limit':
            cancel()
        assert await finishes(task, 6) and task.cancelled()


@pytest.mark.parametrize('timeout', [-1, 0, 5])
@fake_clock
async def test_time_of_wait_for_is_over(timeout):
    async with World(1) as w:
        await w.log_in()
        began = asyncio.get_running_loop().time()
        with pytest.raises(asyncio.TimeoutError):
            await w.client.wait_for('thing', timeout=timeout)
        assert asyncio.get_running_loop().time() - began == pytest.approx(max(timeout, 0))
        assert not w.client._listeners


@pytest.mark.parametrize('cancellations', [1, 2])
@fake_clock
async def test_what_is_waited_for_ends_on_a_cancellation(cancellations):
    """Its cleanup is over when the wait is. A second cancellation doesn't wait for it, and then nobody asks for its error."""
    ended, logged = [], []

    async def work():
        try:
            await asyncio.sleep(100)
        finally:
            try:
                await asyncio.sleep(1)
            finally:
                ended.append(True)
                raise OSError('no network')

    asyncio.get_running_loop().set_exception_handler(lambda _, context: logged.append(context))
    task = asyncio.create_task(utils._wait_for(work(), 60))
    await settle()
    for _ in range(cancellations):
        task.cancel()
        await settle()
    with pytest.raises((asyncio.CancelledError, OSError)):
        await task
    assert ended or cancellations == 2
    await asyncio.sleep(2)
    gc.collect()
    assert ended and not logged


@fake_clock
async def test_result_during_the_cleanup_after_the_time_limit():
    """Before Python 3.12, a cancellation in that time lost the connection that an attempt still returned."""
    ended, got = [], []

    async def work():
        try:
            await asyncio.sleep(100)
        except asyncio.CancelledError:
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.sleep(1)
            await asyncio.sleep(1)
            ended.append(True)
            return 'a connection'

    async def discard(result):
        got.append(result)

    async def call():
        got.append(await utils._wait_for(work(), 5, discard))

    task = asyncio.create_task(call())
    await asyncio.sleep(5.5)
    task.cancel()
    await asyncio.wait([task])
    assert ended and got == ['a connection']


@pytest.mark.skipif(sys.version_info >= (3, 12), reason='asyncio.wait_for() is used as it is')
@pytest.mark.parametrize('expected', [False, True])
@fake_clock
async def test_error_that_comes_with_a_cancellation(expected, caplog):
    """Nobody gets it, so it is logged, also if a second cancellation ends the wait first."""
    for cancellations in range(3):
        caplog.clear()
        error = OSError(cancellations)

        async def work():
            try:
                await asyncio.sleep(0 if cancellations == 0 else 100)
            finally:
                try:
                    await asyncio.sleep(0)
                finally:
                    raise error

        future = asyncio.ensure_future(work())
        task = asyncio.create_task(utils._wait_for(future, 60, None, (OSError,) if expected else ()))
        if cancellations == 0:
            future.add_done_callback(lambda _: task.cancel())
        await settle()
        for _ in range(cancellations):
            task.cancel()
            await turns(1)
        await asyncio.wait([task])
        await settle()
        logged = [record.exc_info[1] for record in caplog.records]
        assert logged == ([error] if task.cancelled() and not expected else []), cancellations


@pytest.mark.asyncio
async def test_wait_for_that_is_never_awaited():
    client = discord.Client(intents=discord.Intents.none())
    await client._async_setup_hook()
    with pytest.warns(RuntimeWarning, match="coroutine 'wait_for' was never awaited"):
        client.wait_for('thing', timeout=5)
        gc.collect()


@pytest.mark.parametrize('timeout', [-1, 0])
@fake_clock
async def test_nothing_begins_without_time(timeout):
    began = []

    async def work():
        began.append(True)

    with pytest.raises(asyncio.TimeoutError):
        await utils._wait_for(work(), timeout)
    await settle()
    assert not began
