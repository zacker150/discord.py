"""One test per bug in ../README.md. Each states the correct behavior, so each fails today.

python -m pytest -q specs/shard-supervisor/repro              every test is an expected failure
python -m pytest -q specs/shard-supervisor/repro --runxfail   shows what goes wrong
"""

import asyncio
import contextlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import discord
from discord import app_commands
from discord.shard import EventItem, EventType

from harness import Bot, SetupError, ends, running, setup, spin, until


def bug(name):
    def decorate(test):
        def run(monkeypatch):
            asyncio.run(asyncio.wait_for(test(monkeypatch), 50))

        run.__name__ = test.__name__
        run.__doc__ = test.__doc__
        return pytest.mark.xfail(strict=True, raises=AssertionError, reason=name)(run)

    return decorate


def is_up(server, bot, shard):
    return len(server.live(shard)) == 1 and not bot.get_shard(shard).is_closed()


@bug('LaunchIgnoresClose')
async def test_close_during_launch_ends_connect(monkeypatch):
    async with running(monkeypatch, wait=False, refuse=True) as (server, bot, _, task):
        await setup(lambda: server.attempts > 1, 'no launch attempt')
        await bot.close()
        await ends(task, 'connect() is still retrying the launch after close()')


@bug('LaunchRecursion')
async def test_launch_survives_a_long_outage(monkeypatch):
    async with running(monkeypatch, shards=1, wait=False) as (_, bot, clock, task):
        clock.delay = 0
        attempts = 0

        async def no_network(_):
            nonlocal attempts
            attempts += 1
            raise OSError('no network')

        bot.http.ws_connect = no_network
        await setup(lambda: task.done() or attempts > 1500, 'too slow', patience=40)
        assert not task.done(), f'connect() gave up after {attempts} attempts: {type(task.exception()).__name__}'


@bug('ConcurrentConnects')
async def test_two_connects_open_one_socket(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        shard = bot.get_shard(0)
        await shard.disconnect()
        await asyncio.gather(shard.connect(), shard.connect())
        await asyncio.wait([task], timeout=0.3)
        died = f', and connect() raised {task.exception()!r}' if task.done() else ''
        assert server.most_live[0] == 1, f'shard 0 had {server.most_live[0]} live sockets{died}'


@bug('ConcurrentConnects')
async def test_connect_during_an_automatic_reconnect_opens_one_socket(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        server.greeting.clear()
        await server.live(0)[0].drop()
        await setup(lambda: server.waiting_for_hello == 1, 'no automatic reconnect')
        call = asyncio.create_task(bot.get_shard(0).connect())
        await asyncio.sleep(0.1)
        server.greeting.set()
        await call
        await asyncio.wait([task], timeout=0.3)
        died = f', and connect() raised {task.exception()!r}' if task.done() else ''
        assert server.most_live[0] == 1, f'shard 0 had {server.most_live[0]} live sockets{died}'


async def leave_a_stale_event(server, bot):
    """Shard 0 drops while the supervisor is busy with shard 1, and the user reconnects shard 0 first."""
    server.greeting.clear()
    await server.live(1)[0].drop()
    await setup(lambda: server.waiting_for_hello == 1, 'shard 1 is not reconnecting')
    held, server.greeting = server.greeting, asyncio.Event()
    server.greeting.set()
    await server.live(0)[0].drop()
    await setup(lambda: bot.get_shard(0).is_closed(), 'shard 0 is not down')
    await asyncio.sleep(0.05)
    await bot.get_shard(0).connect()
    await setup(lambda: server.live(0), 'shard 0 is not back')
    return held


@bug('StaleEvent')
async def test_an_old_event_does_not_replace_a_healthy_socket(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        held = await leave_a_stale_event(server, bot)
        before = server.live(0)
        held.set()
        await setup(lambda: server.live(1), 'shard 1 is not back')
        await asyncio.sleep(0.2)
        assert server.live(0) == before, f'shard 0 was healthy and now has {len(server.live(0))} live sockets'


@bug('StaleEvent')
async def test_an_old_event_does_not_undo_a_disconnect(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        held = await leave_a_stale_event(server, bot)
        await bot.get_shard(0).disconnect()
        assert bot.get_shard(0).is_closed()
        held.set()
        await setup(lambda: server.live(1), 'shard 1 is not back')
        await asyncio.sleep(0.2)
        assert bot.get_shard(0).is_closed(), 'the user disconnected shard 0 and it came back by itself'


async def put_the_supervisor_in_backoff(server, clock):
    clock.frozen = True
    server.refuse = True
    await server.live(1)[0].drop()
    await setup(lambda: clock.asleep == 1, 'no backoff')
    server.refuse = False


@bug('BackoffInSupervisor')
async def test_one_shards_backoff_does_not_delay_another(monkeypatch):
    async with running(monkeypatch) as (server, bot, clock, task):
        await put_the_supervisor_in_backoff(server, clock)
        await server.live(0)[0].drop()
        await setup(lambda: not server.live(0), 'shard 0 did not drop')
        await until(lambda: is_up(server, bot, 0), 'shard 0 waits for the backoff of shard 1')


@bug('BackoffInSupervisor')
async def test_close_does_not_wait_for_a_backoff(monkeypatch):
    async with running(monkeypatch) as (server, bot, clock, task):
        await put_the_supervisor_in_backoff(server, clock)
        await bot.close()
        await ends(task, 'close() is done but connect() is still sleeping through a backoff')


@bug('SwallowedCancel')
async def test_connect_can_be_cancelled_while_a_shard_reconnects(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        server.greeting.clear()
        await server.live(0)[0].drop()
        await setup(lambda: server.waiting_for_hello == 1, 'no automatic reconnect')
        task.cancel()
        await ends(task, 'connect() was cancelled and keeps running')


@bug('CancelledCallLosesShard')
async def test_a_timeout_on_reconnect_does_not_lose_the_shard(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        server.greeting.clear()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(bot.get_shard(0).reconnect(), 0.2)
        server.greeting.set()
        await until(lambda: is_up(server, bot, 0), 'nothing ever reconnects shard 0')


@bug('ReconnectErrorKillsBot')
async def test_a_socket_dropped_before_hello_is_retried(monkeypatch):
    async with running(monkeypatch) as (server, bot, clock, task):
        await put_the_supervisor_in_backoff(server, clock)
        server.drop_before_hello = 1
        clock.frozen = False
        await setup(lambda: task.done() or is_up(server, bot, 1), 'nothing happened')
        assert not task.done(), f'the whole bot stopped: connect() raised {task.exception()!r}'


class Translator(app_commands.Translator):
    """Client.close() waits for unload(), as it does for each voice client to disconnect."""

    def __init__(self, unload):
        self.unload = unload

    async def translate(self, *_):
        return None


@bug('CancelledCloseStopsHalfway')
async def test_a_timeout_on_close_still_closes(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        unload = asyncio.Event()
        await app_commands.CommandTree(bot).set_translator(Translator(unload.wait))
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(bot.close(), 0.1)
        unload.set()
        await ends(task, f'after a timeout on close(), is_closed() is {bot.is_closed()} but connect() never ends')


@bug('CloseStopsOnError')
async def test_an_error_in_close_still_closes(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        await app_commands.CommandTree(bot).set_translator(Translator(AsyncMock(side_effect=ValueError)))
        with contextlib.suppress(ValueError):
            await bot.close()
        await ends(task, 'close() raised, and connect() never ends')


@bug('SocketOpenedDuringClose')
async def test_close_closes_a_socket_that_opens_meanwhile(monkeypatch):
    for rounds in range(8):  # The window is a few rounds of the event loop wide.
        async with running(monkeypatch) as (server, bot, _, task):
            gate = asyncio.Event()
            bot.before_identify_hook = lambda *_, **__: gate.wait()
            await bot.get_shard(1).disconnect()
            call = asyncio.create_task(bot.get_shard(1).connect())
            await setup(lambda: any(c.live and c.shard is None for c in server.connections), 'no socket')
            await asyncio.sleep(0.05)
            closing = asyncio.create_task(bot.close())
            await spin(rounds)
            gate.set()
            await closing
            await ends(call, 'connect() did not end', error=SetupError)
            # This is the shard's own socket: it was opened after close() began, and is never closed.
            keep_alive = bot.get_shard(1)._parent.ws._keep_alive
            assert keep_alive is None, f'close() is done and shard 1 still sends heartbeats (rounds={rounds})'


@bug('QueueStarvation')
async def test_a_failing_shard_does_not_starve_another(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        server.drop_resumes_of = {1}
        await server.live(1)[0].drop()
        await setup(lambda: server.attempts > 5, 'shard 1 is not retrying')
        connection = server.live(0)[0]
        await connection.send(9, False)
        await setup(lambda: not connection.live, 'shard 0 did not drop')
        tries = server.attempts
        await until(
            lambda: is_up(server, bot, 0),
            lambda: f'shard 0 got no turn while shard 1 failed {server.attempts - tries} times',
        )


@bug('QueueStarvation')
async def test_events_of_one_type_are_served_in_order(monkeypatch):
    bot = Bot(intents=discord.Intents.none())
    await bot._async_setup_hook()
    queue = bot._AutoShardedClient__queue
    shards = [SimpleNamespace(id=i, ws=None) for i in range(4)]
    for shard in shards:
        queue.put_nowait(EventItem(EventType.resume, shard, None))
    served = set()
    for _ in range(100):  # Each shard fails and goes back into the queue.
        item = queue.get_nowait()
        served.add(item.shard.id)
        queue.put_nowait(item)
    assert served == {0, 1, 2, 3}, f'in 100 turns only shards {served} were served'


@bug('ErrorAfterClose')
async def test_a_reconnect_cut_off_by_close_does_not_make_connect_raise(monkeypatch):
    for rounds in range(9):  # The window is a few rounds of the event loop wide.
        async with running(monkeypatch) as (server, bot, _, task):
            await bot.get_shard(1).disconnect()
            closing = asyncio.create_task(bot.close())
            await spin(rounds)
            call = asyncio.create_task(bot.get_shard(1).connect())
            await closing
            await ends(task, 'connect() did not end', error=SetupError)
            await ends(call, 'shard.connect() did not end', error=SetupError)
            error = task.exception()
            assert error is None, f'the user closed the bot and connect() raised {error!r} (rounds={rounds})'
