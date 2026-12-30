"""Tests for the bugs in ../README.md. Each states the correct behavior, so those marked @bug fail today.

python -m pytest -q specs/shard-supervisor/repro              every @bug test is an expected failure
python -m pytest -q specs/shard-supervisor/repro --runxfail   shows what goes wrong
"""

import asyncio
import contextlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest

import discord
from discord import app_commands
from discord.gateway import DiscordWebSocket
from discord.shard import EventItem, EventType

from harness import Bot, SetupError, ends, reopen, running, setup, spin, until


def works(test):
    """What works today, and has to go on working with the proposed fixes."""

    def run(monkeypatch):
        asyncio.run(asyncio.wait_for(test(monkeypatch), 50))

    run.__name__ = test.__name__
    run.__doc__ = test.__doc__
    return run


def bug(name):
    return lambda test: pytest.mark.xfail(strict=True, raises=AssertionError, reason=name)(works(test))


def is_up(server, bot, shard):
    return len(server.live(shard)) == 1 and not bot.get_shard(shard).is_closed()


@bug('LaunchIgnoresClose')
async def test_close_during_launch_ends_connect(monkeypatch):
    async with running(monkeypatch, wait=False, refuse=True) as (server, bot, _, task):
        await setup(lambda: server.attempts > 1, 'no launch attempt')
        await bot.close()
        await ends(task, 'connect() is still retrying the launch after close()')


@bug('LaunchIgnoresClose')
async def test_close_ends_the_pause_between_launch_attempts(monkeypatch):
    async with running(monkeypatch, wait=False, refuse=True, own_wait=True) as (server, bot, clock, task):
        clock.frozen = True
        await setup(lambda: server.attempts, 'no launch attempt')
        await asyncio.sleep(0.1)
        await bot.close()
        await ends(task, 'connect() sleeps on after close()')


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


async def check_no_pause_after_close(monkeypatch, hook_raises):
    async with running(monkeypatch) as (server, bot, clock, task):
        gate = asyncio.Event()

        async def hook(*_, **__):
            await gate.wait()
            raise OSError('no network')

        connection = server.live(0)[0]
        if hook_raises:
            bot.before_identify_hook = hook
            await connection.send(9, False)
        else:
            server.greeting.clear()
            await connection.send(7)
        await setup(lambda: len(server.connections) == 3, 'shard 0 is not reconnecting')
        await asyncio.sleep(0.1)
        clock.frozen = True
        await bot.close()  # The attempt can only fail now.
        gate.set()
        await ends(task, 'connect() did not end', error=SetupError)
        await asyncio.sleep(0.05)
        assert clock.asleep == 0, 'the client is closed, and shard 0 waits for its next attempt'


@works
async def test_an_attempt_cut_off_by_close_leaves_no_pause_behind(monkeypatch):
    await check_no_pause_after_close(monkeypatch, hook_raises=False)


@works
async def test_an_attempt_that_raises_after_close_leaves_no_pause_behind(monkeypatch):
    await check_no_pause_after_close(monkeypatch, hook_raises=True)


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


@bug('CancelledCloseStopsHalfway')
async def test_a_timeout_while_the_shards_close_still_closes(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        gate = asyncio.Event()
        close = DiscordWebSocket.close

        async def slow_close(ws, code=4000):
            await gate.wait()
            await close(ws, code)

        monkeypatch.setattr(DiscordWebSocket, 'close', slow_close)
        try:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(bot.close(), 0.1)
            gate.set()
            await ends(task, f'after a timeout on close(), is_closed() is {bot.is_closed()} but connect() never ends')
        finally:
            monkeypatch.setattr(DiscordWebSocket, 'close', close)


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


@bug('SocketOpenedDuringClose')
async def test_close_closes_a_socket_that_a_launch_opens_meanwhile(monkeypatch):
    opened = []
    identify = DiscordWebSocket.identify

    async def record(ws):
        opened.append(ws)
        await identify(ws)

    monkeypatch.setattr(DiscordWebSocket, 'identify', record)
    try:
        for rounds in range(8):  # The window is a few rounds of the event loop wide.
            opened.clear()
            async with running(monkeypatch, wait=False) as (server, bot, _, task):
                gate = asyncio.Event()
                bot.before_identify_hook = lambda shard_id, *, initial: gate.wait() if shard_id else asyncio.sleep(0)
                await setup(lambda: len(server.connections) == 2, 'no socket for shard 1')
                await asyncio.sleep(0.05)
                closing = asyncio.create_task(bot.close())
                await spin(rounds)
                gate.set()
                await closing
                await asyncio.sleep(0.05)
                beating = [ws.shard_id for ws in opened if ws._keep_alive is not None]
                assert not beating, f'close() is done and shards {beating} still send heartbeats (rounds={rounds})'
    finally:
        monkeypatch.setattr(DiscordWebSocket, 'identify', identify)


@bug('QueueStarvation')
async def test_a_failing_shard_does_not_starve_another(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        server.drop_resumes_of = {1}
        await server.live(1)[0].drop()
        await setup(lambda: server.attempts > 5 or is_up(server, bot, 1), 'shard 1 is not retrying')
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


@bug('ErrorAfterClose')
async def test_the_bots_own_close_is_called_once(monkeypatch):
    async with running(monkeypatch, reconnect=False) as (server, bot, _, task):
        unload = asyncio.Event()
        await app_commands.CommandTree(bot).set_translator(Translator(unload.wait))
        closing = asyncio.create_task(bot.close())
        await asyncio.sleep(0.05)
        await server.live(0)[0].drop(4014)
        await asyncio.sleep(0.1)
        unload.set()
        await closing
        await ends(task, 'connect() did not end', error=SetupError)
        assert bot.closes == 1, f'close() ran {bot.closes} times, and connect() raised {task.exception()!r}'


@bug('CloseStopsOnError')
async def test_a_cleanup_can_call_close(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        await app_commands.CommandTree(bot).set_translator(Translator(bot.close))
        closing = asyncio.create_task(bot.close())
        await asyncio.wait([closing], timeout=1)
        await ends(task, 'unload() called close(), and connect() never ends')
        await ends(closing, 'unload() called close(), and close() never ends')


@works
async def test_a_cleanup_can_call_connect(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        await app_commands.CommandTree(bot).set_translator(Translator(bot.connect))
        closing = asyncio.create_task(bot.close())
        await ends(closing, 'unload() called connect(), and close() never ends')
        await ends(task, 'unload() called connect(), and the first connect() never ends')


async def check_pace(monkeypatch, before_hello):
    async with running(monkeypatch) as (server, bot, clock, task):
        clock.frozen = True
        if before_hello:
            server.drop_before_hello = 1000
        else:
            server.drop_logins = 1000
        before = server.attempts
        await server.live(0)[0].send(9, False)
        await asyncio.sleep(0.5)
        tries = server.attempts - before
        assert tries <= 2, f'{tries} attempts in half a second'


@bug('NoBackoff')
async def test_attempts_dropped_before_hello_are_paced(monkeypatch):
    await check_pace(monkeypatch, before_hello=True)


@bug('NoBackoff')
async def test_attempts_dropped_before_ready_are_paced(monkeypatch):
    await check_pace(monkeypatch, before_hello=False)


@bug('DeadResumeUrl')
async def test_a_dead_resume_url_is_given_up(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        server.drop_resumes_of = {1}
        before = server.attempts
        await server.live(1)[0].drop()
        await setup(lambda: not server.live(1) or server.attempts > before, 'shard 1 did not drop')
        await until(
            lambda: is_up(server, bot, 1), lambda: f'{server.attempts - before} attempts, all at the dead resume URL'
        )


@bug('SessionGivenUp')
async def test_a_failed_attempt_keeps_the_session(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        server.identifies.clear()
        server.refuse = True
        before = server.attempts
        await server.live(0)[0].drop()
        await setup(lambda: server.attempts > before + 1, 'no attempt')
        server.refuse = False
        await setup(lambda: is_up(server, bot, 0), 'shard 0 is not back')
        assert server.identifies == [], f'resumed {server.resumes}, new sessions for shards {server.identifies}'


@bug('SessionGivenUp')
async def test_a_network_error_keeps_the_session(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        server.identifies.clear()
        ws = bot.get_shard(0)._parent.ws
        monkeypatch.setattr(ws.socket, 'send_str', AsyncMock(side_effect=ConnectionResetError))
        await server.live(0)[0].send(1)
        await setup(lambda: bot.get_shard(0)._parent.ws is not ws, 'shard 0 did not reconnect')
        await setup(lambda: server.resumes or server.identifies, 'shard 0 did not log in')
        assert server.identifies == [], f'resumed {server.resumes}, new sessions for shards {server.identifies}'


@bug('SessionGivenUp')
async def test_connect_on_a_lost_shard_keeps_the_session(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        server.identifies.clear()
        await leave_a_stale_event(server, bot)
        assert server.identifies == [], f'resumed {server.resumes}, new sessions for shards {server.identifies}'


@works
async def test_a_refused_session_is_given_up(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        server.identifies.clear()
        server.forget_sessions = True
        await server.live(0)[0].send(7)
        await until(lambda: server.identifies, lambda: f'only sent RESUME, {len(server.resumes)} times')
        await until(lambda: is_up(server, bot, 0), 'shard 0 is not back')
        assert (server.resumes, server.identifies) == (['session-0'], [0])


@bug('RefusedSessionLoop')  # The gateway fixes cover this one. These must not undo it.
async def test_a_session_refused_before_hello_is_given_up(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        server.identifies.clear()
        server.drop_before_hello, server.drop_code = 1, 4009
        await server.live(0)[0].send(7)
        await setup(lambda: is_up(server, bot, 0) and server.drop_before_hello == 0, 'shard 0 is not back')
        assert (server.resumes, server.identifies) == ([], [0])


@works
async def test_reconnect_starts_a_new_session(monkeypatch):
    """It closes the connection with 1000, and that ends the session."""
    async with running(monkeypatch) as (server, bot, _, task):
        server.identifies.clear()
        await bot.get_shard(0).reconnect()
        await setup(lambda: is_up(server, bot, 0), 'shard 0 is not back')
        assert (server.resumes, server.identifies) == ([], [0])


@works
async def test_a_cancelled_call_does_not_cut_a_pause_short(monkeypatch):
    async with running(monkeypatch) as (server, bot, clock, task):
        # Shard 0 is lost while the supervisor waits for shard 1, and a user call for shard 0 is cancelled.
        server.greeting.clear()
        await server.live(1)[0].drop()
        await setup(lambda: server.waiting_for_hello == 1, 'shard 1 is not reconnecting')
        await server.live(0)[0].drop()
        await setup(lambda: bot.get_shard(0).is_closed(), 'shard 0 is not down')
        await asyncio.sleep(0.05)
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(bot.get_shard(0).connect(), 0.1)
        clock.frozen = server.refuse = True
        before = server.attempts
        server.greeting.set()
        await setup(lambda: server.attempts > before, 'shard 0 is not reconnecting')
        await asyncio.sleep(0.3)
        # One attempt asks the resume URL and then the default gateway.
        assert server.attempts - before <= 2, f'{server.attempts - before} requests without a pause'


@works
async def test_an_unreachable_resume_url_is_given_up(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        connect, refused = bot.http.ws_connect, []

        async def ws_connect(url, **kwargs):
            if '/resume/' in url:
                refused.append(url)
                raise ConnectionRefusedError
            return await connect(url, **kwargs)

        bot.http.ws_connect = ws_connect
        await server.live(0)[0].drop()
        await setup(lambda: refused, 'shard 0 did not try to resume')
        await until(lambda: is_up(server, bot, 0), 'shard 0 only tries a host that refuses every connection')


@bug('ResumeWithoutSession')
async def test_resume_names_a_session(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        server.drop_logins = 1
        connection = server.live(0)[0]
        await connection.send(9, False)
        await setup(lambda: not connection.live, 'shard 0 did not drop')
        await setup(lambda: server.resumes or is_up(server, bot, 0), 'shard 0 is not back')
        assert None not in server.resumes, f'sent RESUME for the sessions {server.resumes}'


@bug('OrphanConnection')
async def test_a_failed_send_closes_the_connection(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        ws = bot.get_shard(0)._parent.ws

        async def fail(_):
            raise ConnectionResetError('Cannot write to closing transport')

        monkeypatch.setattr(ws.socket, 'send_str', fail)
        await server.live(0)[0].send(1)
        await setup(lambda: bot.get_shard(0)._parent.ws is not ws, 'shard 0 did not reconnect')
        await asyncio.sleep(0.1)
        assert not ws.open, f'the old connection is open, its heartbeat thread runs: {ws._keep_alive is not None}'


@bug('HiddenError')
async def test_connect_raises_the_error_that_stopped_it(monkeypatch):
    async with running(monkeypatch, reconnect=False) as (server, bot, _, task):
        server.refuse = True
        await server.live(0)[0].send(7)  # Discord asks for a reconnect, which then fails.
        await ends(task, 'connect() did not end', error=SetupError)
        assert task.exception() is not None, 'reconnect=False, the gateway is down, and connect() returned as if closed'


@bug('ReconnectFalseIgnored')
async def test_reconnect_false_covers_the_launch(monkeypatch):
    async with running(monkeypatch, wait=False, reconnect=False, refuse=True) as (server, bot, _, task):
        await setup(lambda: server.attempts, 'no launch attempt')
        await ends(task, lambda: f'reconnect=False, and the launch was tried {server.attempts} times')
        assert task.exception() is not None


@bug('ReconnectFalseIgnored')
async def test_reconnect_false_covers_a_lost_connection(monkeypatch):
    async with running(monkeypatch, reconnect=False) as (server, bot, _, task):
        await server.live(0)[0].drop()
        await ends(task, 'reconnect=False, and the lost shard was connected again')
        assert task.exception() is not None


@bug('CancelledDisconnect')
async def test_a_cancelled_disconnect_closes_the_socket(monkeypatch):
    for rounds in range(6):  # The window is a few rounds of the event loop wide.
        async with running(monkeypatch) as (server, bot, _, task):
            connection, shard = server.live(0)[0], bot.get_shard(0)._parent
            cancel_worker = Mock(wraps=shard._cancel_task)
            monkeypatch.setattr(shard, '_cancel_task', cancel_worker)
            call = asyncio.create_task(bot.get_shard(0).disconnect())
            await spin(rounds)
            started = cancel_worker.called
            call.cancel()
            await asyncio.wait([call], timeout=1)
            await asyncio.sleep(0.2)
            if started:
                assert not connection.live, f'nobody reads shard 0 any more, and its socket is open (rounds={rounds})'


@bug('OldOpeningSurvives')
async def test_an_old_connect_ends_when_the_client_is_reopened(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        gate = asyncio.Event()
        bot.before_identify_hook = lambda *_, **__: gate.wait()
        connection = server.live(0)[0]
        await connection.send(9, False)
        await setup(lambda: not connection.live, 'shard 0 did not drop')
        await asyncio.sleep(0.1)
        await bot.close()
        del bot.before_identify_hook
        new = await reopen(bot)
        try:
            await setup(lambda: is_up(server, bot, 0) and is_up(server, bot, 1), 'the client did not reopen')
            gate.set()
            await ends(task, 'two connect() loops run for one client')
        finally:
            await bot.close()
            await asyncio.wait([new], timeout=1)


@bug('OldOpeningSurvives')
async def test_an_old_launch_does_not_go_on_in_the_reopened_client(monkeypatch):
    async with running(monkeypatch, wait=False) as (server, bot, _, task):
        gate = asyncio.Event()
        bot.before_identify_hook = lambda *_, **__: gate.wait()
        await setup(lambda: any(c.live for c in server.connections), 'no launch')
        await asyncio.sleep(0.1)
        await bot.close()
        del bot.before_identify_hook
        new = await reopen(bot)
        try:
            await setup(lambda: is_up(server, bot, 0) and is_up(server, bot, 1), 'the client did not reopen')
            gate.set()
            await asyncio.wait([task], timeout=0.5)
            await asyncio.sleep(0.2)  # a socket that it opened needs a moment to log in
            assert server.most_live == {0: 1, 1: 1}, f'the most live sockets that each shard had: {server.most_live}'
        finally:
            await bot.close()
            await asyncio.wait([new], timeout=1)


@works
async def test_an_old_connect_does_not_wait_for_the_next_closing(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        gate, voice = asyncio.Event(), asyncio.Event()
        bot.before_identify_hook = lambda *_, **__: gate.wait()
        connection = server.live(0)[0]
        await connection.send(9, False)
        await setup(lambda: not connection.live, 'shard 0 did not drop')
        await asyncio.sleep(0.1)
        await bot.close()
        del bot.before_identify_hook
        new = await reopen(bot)
        await setup(lambda: is_up(server, bot, 0) and is_up(server, bot, 1), 'the client did not reopen')
        bot._connection._voice_clients[1] = SimpleNamespace(disconnect=lambda *, force: voice.wait())
        closing = asyncio.create_task(bot.close())
        try:
            await asyncio.sleep(0.05)
            gate.set()
            await ends(task, 'the connect() of the first opening waits for the closing of the second')
            assert not closing.done()
        finally:
            voice.set()
            await closing
            await asyncio.wait([new], timeout=1)


@bug('OldOpeningSurvives')
async def test_an_old_attempt_dispatches_nothing_to_the_reopened_client(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        gate, lost = asyncio.Event(), []

        async def old_hook(*_, **__):
            await gate.wait()
            raise OSError('no network')

        async def on_shard_disconnect(shard_id):
            lost.append(shard_id)

        bot.before_identify_hook = old_hook
        connection = server.live(0)[0]
        await connection.send(9, False)
        await setup(lambda: not connection.live, 'shard 0 did not drop')
        await asyncio.sleep(0.1)
        await bot.close()
        del bot.before_identify_hook
        new = await reopen(bot)
        try:
            await setup(lambda: is_up(server, bot, 0) and is_up(server, bot, 1), 'the client did not reopen')
            bot.event(on_shard_disconnect)
            gate.set()
            await asyncio.sleep(0.2)
            assert lost == [], f'the reopened client is up and got shard_disconnect for shards {lost}'
        finally:
            await bot.close()
            await asyncio.wait([new], timeout=1)


@bug('OldShardSurvives')
async def test_clear_forgets_the_shards_of_a_closed_client(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        await bot.close()
        assert sorted(bot.shards) == [0, 1]
        bot.clear()
        assert not bot.shards, f'after close() and clear(), shards still lists {sorted(bot.shards)}'


@bug('OldShardSurvives')
async def test_an_old_shard_stays_closed_when_the_client_is_reopened(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        old = bot.get_shard(0)
        await bot.close()
        new = await reopen(bot)
        try:
            await setup(lambda: server.live(0) and server.live(1), 'the client did not reopen')
            await old.connect()
            await asyncio.sleep(0.2)
            assert server.most_live[0] == 1, f'shard 0 had {server.most_live[0]} live sockets'
        finally:
            await bot.close()
            await asyncio.wait([new], timeout=1)
            await old._parent.ws.close()


async def check_restart(server, bot, task):
    """`await bot.start(token); bot.clear()`, while something else closes the bot and disconnecting voice takes a while."""
    bot._connection._voice_clients[1] = SimpleNamespace(disconnect=lambda *, force: asyncio.sleep(0.5))
    closing = asyncio.create_task(bot.close())
    await asyncio.sleep(0.05)
    server.greeting.set()
    await ends(task, 'connect() did not end')
    assert bot._closing_task.done(), 'start() returned while the client was still closing'
    bot.clear()
    await closing


@bug('ReturnsWhileClosing')
async def test_start_returns_once_closed_while_a_shard_reconnects(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        server.greeting.clear()
        await server.live(0)[0].send(7)
        await setup(lambda: server.waiting_for_hello == 1, 'shard 0 is not reconnecting')
        await check_restart(server, bot, task)


@bug('ReturnsWhileClosing')
async def test_start_returns_once_closed_while_a_shard_launches(monkeypatch):
    async with running(monkeypatch, wait=False) as (server, bot, _, task):
        server.greeting.clear()
        await setup(lambda: server.waiting_for_hello == 1, 'no launch')
        await check_restart(server, bot, task)


def test_connect_on_a_closed_client_returns_in_another_event_loop(monkeypatch):
    async def first():
        async with running(monkeypatch) as (_, bot, _, task):
            await bot.close()
            await ends(task, 'connect() did not end')
            return bot

    bot = asyncio.run(first())
    asyncio.run(asyncio.wait_for(bot.connect(), 5))


@bug('ClearDuringClose')
async def test_clear_while_closing_leaves_the_reopened_client_alone(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        gate = asyncio.Event()
        voice = SimpleNamespace(disconnect=lambda *, force: gate.wait())
        bot._connection._voice_clients[1] = voice
        closing = asyncio.create_task(bot.close())
        await spin(5)
        try:
            bot.clear()
        except discord.ClientException:
            assert len(bot.shards) == 2, 'clear() raised, but forgot the shards'
            gate.set()
            await closing
            codes = [c.close_code for c in server.connections]
            assert codes == [1000, 1000], f'the shards were closed with {codes}'
            new = await reopen(bot)
        else:
            new = asyncio.create_task(bot.start('token'))
        try:
            await setup(lambda: len(server.connections) == 4, 'the client did not reopen')
            await setup(lambda: all(c.ready.is_set() for c in server.connections), 'the new shards are not up')
            gate.set()
            await closing
            await asyncio.sleep(0.2)
            assert not bot.is_closed()
            assert not new.done(), 'the old closing ended the new connect()'
            assert is_up(server, bot, 0) and is_up(server, bot, 1), 'the old closing closed the new shards'
        finally:
            await bot.close()
            await asyncio.wait([new], timeout=1)


@works
async def test_clear_on_a_connected_client_only_empties_the_cache(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        bot.clear()
        assert sorted(bot.shards) == [0, 1], 'clear() forgot shards that are still connected'
        await server.live(0)[0].send(7)
        await setup(lambda: len(server.connections) == 3, 'shard 0 did not reconnect')
        await until(lambda: is_up(server, bot, 0) and is_up(server, bot, 1), 'a shard is down after clear()')
        await bot.close()
        await ends(task, 'connect() did not end')
        codes = [c.close_code for c in server.connections[1:]]
        assert codes == [1000, 1000], f'close() closed the shards with {codes}'


@works
async def test_dispatch_from_another_thread(monkeypatch):
    """For example the `after` callback of VoiceClient.play, or a web server with its own event loop."""
    async with running(monkeypatch) as (_, bot, _, _):
        loops = []

        async def on_song_end():
            loops.append(asyncio.get_running_loop())

        async def in_own_loop():
            bot.dispatch('song_end')

        bot.event(on_song_end)
        await asyncio.to_thread(bot.dispatch, 'song_end')
        await asyncio.to_thread(asyncio.run, in_own_loop())
        await until(lambda: len(loops) == 2, 'the handlers did not run')
        assert loops == [asyncio.get_running_loop()] * 2


@works
async def test_dispatch_after_close_and_clear(monkeypatch):
    async with running(monkeypatch) as (_, bot, _, _):
        seen = []

        async def on_song_end(when):
            seen.append(when)

        bot.event(on_song_end)
        await bot.close()
        bot.dispatch('song_end', 'closed')
        bot.clear()
        bot.dispatch('song_end', 'cleared')
        await until(lambda: seen == ['closed', 'cleared'], lambda: f'only handled {seen}')


@works
async def test_a_connector_from_the_user_is_never_replaced(monkeypatch):
    mine, second = aiohttp.TCPConnector(), aiohttp.TCPConnector()
    async with running(monkeypatch, connector=mine) as (server, bot, _, task):
        assert bot.http.connector is mine
        await bot.close()
        await ends(task, 'connect() did not end')
        bot.clear()
        with pytest.raises(RuntimeError):
            await bot.start('token')
        assert bot.http.connector is mine
        bot.http.connector = second
        new = asyncio.create_task(bot.start('token'))
        try:
            await until(lambda: is_up(server, bot, 0) and is_up(server, bot, 1), 'the client did not reopen')
            assert bot.http.connector is second
        finally:
            await bot.close()
            await asyncio.wait([new], timeout=1)


@bug('PresenceDuringLaunch')
async def test_change_presence_during_launch(monkeypatch):
    async with running(monkeypatch, shards=3, wait=False) as (server, bot, _, task):
        gate = asyncio.Event()
        bot.before_identify_hook = lambda shard_id, *, initial: gate.wait() if shard_id == 1 else asyncio.sleep(0)
        await setup(lambda: server.live(0) and bot.shards, 'shard 0 is not up')
        async with bot.get_shard(0)._parent.ws._rate_limiter.lock:  # As when it is rate limited.
            call = asyncio.create_task(bot.change_presence())
            await asyncio.sleep(0.05)
            gate.set()
            await setup(lambda: len(bot.shards) == 3, 'no launch')
        await asyncio.wait([call], timeout=1)
        assert call.exception() is None, f'change_presence() raised {call.exception()!r}'
