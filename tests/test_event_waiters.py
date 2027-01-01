"""Waiting for events, and who else gets them: Client.wait_for, Client.dispatch and the listeners of a Bot.

specs/event-waiters has a model of this. The section titles below are the names of the bugs in its README.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import gc
import inspect
import sys
import threading
import time
import weakref

import discord
import pytest
from discord.ext import commands

from fake_views import CHANNEL, on_fake_clock
from fakes import clock, payloads
from fakes.clock import settle, until
from fakes.gateway import Gateway, Server
from state_world import World


class Bot(commands.Bot):
    def __init__(self):
        super().__init__('!', intents=discord.Intents.none())
        self.handled = []

    async def on_ping(self, number):
        self.handled.append(number)

    def wait(self, check=None, **options):
        """A task that waits for a ping."""
        return asyncio.create_task(self.wait_for('ping', check=check, **options))


def with_bot(function):
    """Runs an async test on virtual time, with a Bot that isn't connected as its argument `bot`."""

    async def main(**kwargs):
        bot = Bot()
        async with bot:
            await asyncio.wait_for(function(bot, **kwargs), 1000)

    @functools.wraps(function)
    def test(**kwargs):
        clock.run(main(**kwargs))

    # pytest must not take `bot` for a fixture
    signature = inspect.signature(function)
    test.__signature__ = signature.replace(parameters=[p for n, p in signature.parameters.items() if n != 'bot'])
    return test


async def ends(task):
    """How a wait that should be over has ended."""
    await settle()
    assert task.done(), 'still waiting'
    return 'cancelled' if task.cancelled() else task.exception() or task.result()


# OwnCancel: a check ends its own wait and then answers. Setting the result raised an error out of dispatch()


@pytest.mark.parametrize('answer', ['yes', 'no', 'error', 'cancelled'])
@with_bot
async def test_check_that_cancels_its_own_wait(bot, answer, caplog):
    def check(number):
        own.cancel()
        if answer == 'error':
            raise ValueError
        if answer == 'cancelled':
            raise asyncio.CancelledError
        return answer == 'yes'

    first, own, last = bot.wait(), bot.wait(check), bot.wait()
    await settle()
    bot.dispatch('ping', 1)
    assert [await ends(task) for task in (first, own, last)] == [1, 'cancelled', 1]
    # Nobody else would see the error
    logged = [type(record.exc_info[1]) for record in caplog.records if record.exc_info]
    assert logged == ([ValueError] if answer == 'error' else [])

    # The first wait has its result. Another event must not touch it
    bot.dispatch('ping', 2)
    await settle()
    assert bot.handled == [1, 2]


# BadAnswer, CancelledAnswer: a check fails in a way that dispatch() passed on to its caller


class Array:
    """Like one of numpy."""

    def __bool__(self):
        raise ValueError('ambiguous')


def raise_cancelled(number):
    raise asyncio.CancelledError


@pytest.mark.parametrize(
    'check, outcome',
    [
        (lambda number: 1 / 0, ZeroDivisionError),
        (lambda number: Array(), ValueError),
        (lambda number: next(iter(())), RuntimeError),  # StopIteration. Before Python 3.13 a future refuses it
        (raise_cancelled, 'cancelled'),
    ],
    ids=['error', 'bool', 'StopIteration', 'CancelledError'],
)
@with_bot
async def test_check_that_fails(bot, check, outcome):
    first, failing, last = bot.wait(), bot.wait(check), bot.wait()
    await settle()
    bot.dispatch('ping', 1)
    bot.dispatch('ping', 2)
    end = await ends(failing)
    assert end == outcome or isinstance(outcome, type) and type(end) is outcome
    assert [await ends(first), await ends(last)] == [1, 1]
    assert bot.handled == [1, 2]


@pytest.mark.parametrize('error', [KeyboardInterrupt, SystemExit])
@with_bot
async def test_check_that_ends_the_program(bot, error):
    def check(number):
        raise error

    bot.wait(check)
    await settle()
    with pytest.raises(error):
        bot.dispatch('ping', 1)


@on_fake_clock
async def test_bot_stays_connected(d):
    """The same with a message from Discord. The error ended Client.start(), and with it the bot."""
    handled = []

    @d.client.event
    async def on_message(message):
        handled.append(message.content)

    def check(message):
        own.cancel()
        return True

    own = asyncio.create_task(d.client.wait_for('message', check=check))
    other = asyncio.create_task(d.client.wait_for('message'))
    await settle()
    for content in ('one', 'two'):
        d.api.store.write({'content': content}, 0, str(CHANNEL), author=d.api.user)
        await d.seen()
    assert (await other).content == 'one'
    assert handled == ['one', 'two']
    assert not d.client.is_closed()


@with_bot
async def test_check_that_ends_other_waits(bot):
    def check(number):
        before.cancel()
        after.cancel()
        return True

    asked = []
    before, own, after = bot.wait(lambda number: False), bot.wait(check), bot.wait(asked.append)
    last = bot.wait()
    await settle()
    bot.dispatch('ping', 1)
    assert [await ends(task) for task in (before, own, after, last)] == ['cancelled', 1, 'cancelled', 1]
    assert asked == []


@pytest.mark.parametrize('args, result', [((), None), ((0,), 0), (((),), ()), ((None,), None), ((1, 2), (1, 2))])
@with_bot
async def test_result(bot, args, result):
    waiting = asyncio.create_task(bot.wait_for('pong'))
    await settle()
    bot.dispatch('pong', *args)
    assert await waiting == result


# NestedEvent: a check dispatches the event that it is checking. Waiters were removed by indexes that were out of date


@with_bot
async def test_event_inside_of_a_check(bot):
    def check(number):
        if number == 1:
            bot.dispatch('ping', 2)
        return number == 4

    second, first = bot.wait(lambda number: number == 2), bot.wait(lambda number: number == 1)
    nesting, also_first = bot.wait(check), bot.wait(lambda number: number == 1)
    await settle()
    bot.dispatch('ping', 1)
    assert [await ends(task) for task in (second, first, also_first)] == [2, 1, 1]
    bot.dispatch('ping', 3)
    bot.dispatch('ping', 4)
    assert await ends(nesting) == 4
    assert bot.handled == [2, 1, 3, 4]


@with_bot
async def test_every_wait_ends_inside_of_a_check(bot):
    def check(number):
        if number == 1:
            bot.dispatch('ping', 2)
            late.append(bot.wait())
        return True

    late = []
    nesting, other = bot.wait(check), bot.wait()
    await settle()
    bot.dispatch('ping', 1)
    assert [await ends(nesting), await ends(other)] == [2, 2]
    bot.dispatch('ping', 3)
    assert await ends(late[0]) == 3
    assert bot.handled == [2, 1, 3]


# JoinsEvent: a check calls wait_for(). The new wait got the event from before it


@with_bot
async def test_wait_that_starts_inside_of_a_check(bot):
    def check(number):
        if not late:
            late.append(bot.wait())
        return False

    late = []
    waiting = bot.wait(check)
    await settle()
    bot.dispatch('ping', 1)
    await settle()
    bot.dispatch('ping', 2)
    assert await ends(late[0]) == 2
    assert not waiting.done()


# EndedKept, NeverStarted: a wait is over, but the client still has its check


class Payload:
    """Something that a check refers to."""

    def check(self, number):
        return True


@pytest.mark.parametrize('end', ['event', 'timeout', 'cancel', 'cancel at once', 'never awaited', 'error'])
@with_bot
async def test_check_is_freed_after_the_wait(bot, end):
    def fails(number, payload):
        raise ValueError

    payload = Payload()
    freed = weakref.ref(payload)
    check = functools.partial(fails, payload=payload) if end == 'error' else payload.check
    coroutine = bot.wait_for('PING', check=check, timeout=5 if end == 'timeout' else None)
    del payload, check
    if end == 'never awaited':
        with pytest.warns(RuntimeWarning, match='never awaited'):
            del coroutine
    else:
        task = asyncio.create_task(coroutine)
        del coroutine
        if end != 'cancel at once':
            await settle()
            assert freed()
        if end in ('event', 'error'):
            bot.dispatch('ping', 1)
        elif end == 'timeout':
            await asyncio.sleep(6)
        else:
            task.cancel()
        await asyncio.wait([task])
        if end == 'cancel at once':
            del task  # It has the coroutine, which was never started
        elif end == 'timeout':
            assert type(task.exception()) is asyncio.TimeoutError
        elif end == 'error':
            assert type(task.exception()) is ValueError
            del task  # The traceback has the check
    await settle()
    gc.collect()
    assert freed() is None
    assert not bot._listeners  # An app can have any number of event names


def test_coroutine_that_is_dropped_after_its_loop(monkeypatch):
    """Nothing can run in a closed loop any more. That is no error."""
    bot = Bot()

    async def main():
        await bot._async_setup_hook()
        return bot.wait_for('ping')

    loop = asyncio.new_event_loop()
    coroutine = loop.run_until_complete(main())
    loop.close()
    errors = []
    monkeypatch.setattr(sys, 'unraisablehook', lambda error: errors.append(repr(error.exc_value)))
    with pytest.warns(RuntimeWarning, match='never awaited'):
        del coroutine
        gc.collect()
    assert errors == []


def test_coroutine_that_is_dropped_in_another_thread():
    """The garbage collector runs in any thread. The event loop sleeps, and has to wake up for it."""
    bot = Bot()

    async def main():
        await bot._async_setup_hook()
        loop, over = asyncio.get_running_loop(), asyncio.Event()
        coroutines = [bot.wait_for('ping')]
        [future] = bot._listeners['ping']
        ended = threading.Event()
        future.add_done_callback(lambda _: ended.set())

        def drop():
            time.sleep(0.1)  # Until the loop sleeps
            coroutines.clear()
            gc.collect()
            woken.append(ended.wait(5))
            loop.call_soon_threadsafe(over.set)

        thread = threading.Thread(target=drop)
        thread.start()
        await over.wait()
        thread.join()

    woken = []
    with pytest.warns(RuntimeWarning, match='never awaited'):
        asyncio.run(main())
    assert woken == [True]
    assert not bot._listeners


@with_bot
async def test_waits_that_end_leave_the_others(bot):
    tasks = [bot.wait(timeout=5 if number % 3 == 0 else None) for number in range(30)]
    await settle()
    for task in tasks[1::3]:
        task.cancel()
    await asyncio.sleep(6)
    bot.dispatch('ping', 1)
    assert [await ends(task) for task in tasks[2::3]] == [1] * 10
    assert all(task.cancelled() for task in tasks[1::3])
    assert {type(task.exception()) for task in tasks[::3]} == {asyncio.TimeoutError}


@with_bot
async def test_wait_across_a_reopening(bot):
    """close() and clear() leave a wait alone, as before."""
    waiting = bot.wait()
    await settle()
    await bot.close()
    bot.clear()
    async with bot:
        bot.dispatch('ping', 1)
        assert await ends(waiting) == 1


# ClosedLoop, ClosedKept: a wait belongs to an event loop that was closed. asyncio.run() cancels such tasks, loop.close() does not


@pytest.mark.parametrize('answer', ['yes', 'error'])
@pytest.mark.parametrize('closed', ['before', 'after'])
def test_wait_of_a_closed_loop(closed, answer, caplog):
    """The loop is closed before or after the client is set up in another one."""
    bot, asked = Bot(), []

    def check(number):
        asked.append(number)
        return 1 / 0 if answer == 'error' else True

    async def first():
        await bot._async_setup_hook()
        task = bot.wait(check)
        await asyncio.sleep(0)
        return task

    async def second():
        await bot._async_setup_hook()
        loop.close()
        waiting = bot.wait()
        bot.dispatch('ping', 1)
        bot.dispatch('ping', 2)
        assert await ends(waiting) == 1

    loop = asyncio.new_event_loop()
    old = loop.run_until_complete(first())
    if closed == 'before':
        loop.close()
    asyncio.run(second())
    assert bot.handled == [1, 2]
    assert asked == ([] if closed == 'before' else [1])
    assert not bot._listeners
    assert not [record for record in caplog.records if record.exc_info]  # Nobody waits for the error either
    assert not old.done()
    old._log_destroy_pending = False  # type: ignore # asyncio would log it


def test_wait_of_another_open_loop():
    """It gets its event, as before."""
    bot = Bot()

    async def first():
        await bot._async_setup_hook()
        task = bot.wait()
        await asyncio.sleep(0)
        return task

    async def second():
        await bot._async_setup_hook()
        bot.dispatch('ping', 1)

    loop = asyncio.new_event_loop()
    task = loop.run_until_complete(first())
    asyncio.run(second())
    assert loop.run_until_complete(ends(task)) == 1
    loop.close()


# ClearInCheck: a check calls clear() while the library handles the deletion of a cached message


DELETIONS = {
    'raw_message_delete': ('MESSAGE_DELETE', {'id': '42'}),
    'message_delete': ('MESSAGE_DELETE', {'id': '42'}),
    'raw_bulk_message_delete': ('MESSAGE_DELETE_BULK', {'ids': ['41', '42']}),
    'bulk_message_delete': ('MESSAGE_DELETE_BULK', {'ids': ['41', '42']}),
}


@contextlib.asynccontextmanager
async def cached_messages(shards=None):
    """A connected client whose cache has the messages 41, 42 and 43."""
    async with World(1, shards=shards, chunk_guilds_at_startup=False) as world:
        await world.up(1, channels=[payloads.channel(10)])
        for number in (41, 42, 43):
            await world.emit('MESSAGE_CREATE', payloads.message(number, channel_id='10'))
        yield world


@pytest.mark.parametrize('event', DELETIONS)
@pytest.mark.parametrize('shards', [None, 1])
def test_clear_in_a_check_of_a_deletion(shards, event):
    async def main():
        async with cached_messages(shards) as world:

            def check(_):
                world.client.clear()
                return True

            waiting = asyncio.create_task(world.client.wait_for(event, check=check))
            # The library dispatches the raw event first. The other one still follows
            also = asyncio.create_task(world.client.wait_for(event.replace('raw_', '')))
            await settle()
            name, data = DELETIONS[event]
            await world.emit(name, {'channel_id': '10', **data})
            await ends(waiting)
            await ends(also)
            assert not world.task.done(), 'the connection has ended'
            assert not world.client.cached_messages

            # The next message arrives, and is cached and deleted as always
            await world.emit('MESSAGE_CREATE', payloads.message(44, channel_id='10'))
            assert [message.id for message in world.client.cached_messages] == [44]
            await world.emit('MESSAGE_DELETE', {'channel_id': '10', 'id': '44'})
            assert not world.client.cached_messages

    clock.run(main())


@pytest.mark.parametrize('change', ['clear', 'append'])
@pytest.mark.parametrize('event', ['raw_bulk_message_delete', 'bulk_message_delete'])
def test_check_that_changes_the_deleted_messages(event, change):
    """Exactly the messages that Discord deleted leave the cache. Both events have the list that the check changed."""

    async def main():
        async with cached_messages() as world:
            kept = world.client.cached_messages[-1]

            def check(deleted):
                messages = deleted if isinstance(deleted, list) else deleted.cached_messages
                messages.clear() if change == 'clear' else messages.append(kept)
                return True

            waiting = asyncio.create_task(world.client.wait_for(event, check=check))
            both = [asyncio.create_task(world.client.wait_for(name)) for name in ('raw_bulk_message_delete', 'bulk_message_delete')]
            await settle()
            await world.emit('MESSAGE_DELETE_BULK', {'channel_id': '10', 'ids': ['41', '42']})
            await ends(waiting)
            raw = await ends(both[0])
            if raw.cached_messages or event == 'bulk_message_delete':
                assert await ends(both[1]) is raw.cached_messages
            else:
                assert not both[1].done(), 'on_bulk_message_delete would get an empty list'
                both[1].cancel()
            assert not world.task.done(), 'the connection has ended'
            assert list(world.client.cached_messages) == [kept]

    clock.run(main())


def test_check_that_adds_to_a_deletion_of_unknown_messages():
    """on_bulk_message_delete is only for deletions of messages in the cache."""

    async def main():
        async with cached_messages() as world:
            kept = list(world.client.cached_messages)

            def check(raw):
                raw.cached_messages.append(kept[0])
                return True

            raw = asyncio.create_task(world.client.wait_for('raw_bulk_message_delete', check=check))
            bulk = asyncio.create_task(world.client.wait_for('bulk_message_delete'))
            await settle()
            await world.emit('MESSAGE_DELETE_BULK', {'channel_id': '10', 'ids': ['7', '8']})
            await ends(raw)
            assert not bulk.done() and list(world.client.cached_messages) == kept
            bulk.cancel()

    clock.run(main())


# ClosedWait: wait_for() on a closed client. Client raised an AttributeError, and AutoShardedClient waited


CLIENTS = pytest.mark.parametrize('options', [{}, {'shard_count': 1}], ids=['client', 'sharded'])


def new_client(options):
    return (discord.AutoShardedClient if options else discord.Client)(intents=discord.Intents.none(), **options)


@CLIENTS
def test_wait_on_a_closed_client(options):
    async def main():
        client = new_client(options)
        async with client:
            before = asyncio.create_task(client.wait_for('ping'))
            await settle()
        with pytest.raises(discord.ClientException, match='closed'):
            client.wait_for('ping')
        assert list(client._listeners) == ['ping'] and len(client._listeners['ping']) == 1

        client.clear()
        after = asyncio.create_task(client.wait_for('ping'))
        await settle()
        client.dispatch('ping', 1)
        assert [await ends(task) for task in (before, after)] == [1, 1]

    clock.run(main())


@pytest.mark.parametrize('ending', [OSError, asyncio.CancelledError])
@CLIENTS
def test_wait_after_a_close_that_did_not_succeed(options, ending):
    async def cut_short():
        if ending is asyncio.CancelledError:
            asyncio.current_task().cancel()
            await asyncio.sleep(0)
        raise OSError

    async def main():
        client = new_client(options)
        await client._async_setup_hook()
        client._connection.close = cut_short
        with pytest.raises(ending):
            await client.close()
        with pytest.raises(discord.ClientException, match='closed'):
            client.wait_for('ping')

        client.clear()
        waiting = asyncio.create_task(client.wait_for('ping'))
        await settle()
        client.dispatch('ping', 1)
        assert await ends(waiting) == 1

    clock.run(main())


@CLIENTS
def test_wait_while_the_client_closes(options):
    """What the client cleans up can still wait for events."""

    class Translator(discord.app_commands.Translator):
        async def unload(self):
            waiting = asyncio.create_task(client.wait_for('ping'))
            await settle()
            client.dispatch('ping', 1)
            heard.append(await waiting)

    async def main():
        await discord.app_commands.CommandTree(client).set_translator(Translator())
        async with client:
            pass

    client, heard = new_client(options), []
    clock.run(main())
    assert heard == [1]


# OldLoop: a wait begins after clear() in another event loop than the last opening, and before login()


READY = pytest.mark.parametrize('first', ['nobody waited', 'somebody waited'])


@contextlib.asynccontextmanager
async def served(client):
    """Discord, in memory, for the event loop of this opening."""
    server = Server(Gateway(asyncio.get_running_loop().time, []))
    with server.serving(client, memory=True):
        yield server.gateway.token
    await server.cleanup()


async def first_opening(client, waits):
    async with served(client) as token:
        start = asyncio.create_task(client.start(token))
        await asyncio.sleep(0)
        if waits:
            # login() has made the asyncio.Event. A task that has to wait for it ties it to this event loop
            waiting = asyncio.create_task(client.wait_until_ready())
            await asyncio.sleep(0)
            assert not client.is_ready()
        await until(client.is_ready)
        if waits:
            await waiting
        await client.close()
        await start


@READY
@CLIENTS
@pytest.mark.parametrize('when', ['after clear()', 'before clear()', 'clear() in the first loop'])
def test_wait_until_ready_before_start_in_another_loop(options, first, when):
    """It raised a RuntimeError if a task had waited in the first loop, and waited forever otherwise."""
    client = new_client({**options, 'guild_ready_timeout': 0})

    async def second():
        async with served(client) as token:
            if when == 'after clear()':
                client.clear()
            waiting = [asyncio.create_task(client.wait_until_ready()) for _ in range(2)]
            await settle()
            if when == 'before clear()':
                client.clear()
            start = asyncio.create_task(client.start(token))
            await until(client.is_ready)
            assert [await ends(task) for task in waiting] == [None, None]
            await client.close()
            await start

    clock.run(first_opening(client, first == 'somebody waited'))
    if when == 'clear() in the first loop':
        client.clear()
    clock.run(second())


@CLIENTS
def test_wait_for_before_start_in_another_loop(options):
    client = new_client({**options, 'guild_ready_timeout': 0})
    heard = []

    @client.event
    async def on_ping(number):
        heard.append(number)

    async def second():
        async with served(client) as token:
            client.clear()
            waiting = [asyncio.create_task(client.wait_for(event)) for event in ('ready', 'ping', 'pong')]
            await settle()
            client.dispatch('ping', 1)
            assert await ends(waiting[1]) == 1
            start = asyncio.create_task(client.start(token))
            await until(client.is_ready)
            client.dispatch('pong', 2)
            assert [await ends(task) for task in waiting] == [None, 1, 2]
            await client.close()
            await start
        assert not client._listeners

    clock.run(first_opening(client, False))
    clock.run(second())
    assert heard == [1]


@CLIENTS
def test_event_before_start_in_another_loop(options):
    """The handler ran in the last event loop, or dispatch() raised because that one was closed."""
    client = new_client(options)
    heard = []

    @client.event
    async def on_ping(number):
        heard.append((number, asyncio.get_running_loop()))

    async def first():
        async with client:
            pass

    async def second():
        client.clear()
        client.dispatch('ping', 1)
        await settle()
        assert heard == [(1, asyncio.get_running_loop())]

    clock.run(first())
    clock.run(second())


def test_an_open_client_keeps_its_loop():
    """Its event loop can pause while another one runs. It goes on with the client afterwards."""
    client, heard = new_client({}), []

    @client.event
    async def on_ping(number):
        heard.append(number)

    async def elsewhere():
        client.dispatch('ping', 1)

    loop = asyncio.new_event_loop()
    loop.run_until_complete(client._async_setup_hook())
    waiting = loop.create_task(client.wait_until_ready())
    loop.run_until_complete(settle())
    asyncio.run(elsewhere())
    assert client.loop is loop and heard == []
    loop.run_until_complete(settle())
    assert heard == [1]
    client._ready.set()
    loop.run_until_complete(waiting)
    loop.close()


@pytest.mark.parametrize('closing', [False, True])
def test_a_client_that_was_not_closed_stays_ready(closing):
    """Its event loop is gone, but the client isn't between two openings."""
    client, loop = new_client({}), asyncio.new_event_loop()

    async def elsewhere():
        await asyncio.wait_for(client.wait_until_ready(), 1)

    loop.run_until_complete(client._async_setup_hook())
    client._ready.set()
    if closing:
        client._closing_task = loop.create_future()
    loop.close()
    asyncio.run(elsewhere())
    assert client.is_ready() and client.loop is loop


@CLIENTS
@pytest.mark.parametrize('call', ['nothing', 'wait_until_ready', 'dispatch'])
def test_a_client_whose_close_never_ran_stays_ready(options, call):
    """Also in another event loop, until close() is repeated. What is called there before that makes no difference."""
    client, seen = new_client(options), []

    @client.event
    async def on_ping():
        pass

    class Voice(discord.VoiceProtocol):
        async def disconnect(self, *, force):
            seen.append(client.is_ready())
            await asyncio.wait_for(client.wait_until_ready(), 1)
            client._connection._remove_voice_client(1)

    async def first():
        await client._async_setup_hook()
        client._ready.set()
        asyncio.create_task(client.close())  # asyncio.run() cancels it before its first step

    async def second():
        if call == 'wait_until_ready':
            await asyncio.wait_for(client.wait_until_ready(), 1)
        elif call == 'dispatch':
            client.dispatch('ping')
        seen.append(client.is_ready())
        await client.close()
        seen.append(client.is_ready())

    asyncio.run(first())
    client._connection._add_voice_client(1, Voice(client, 1))
    asyncio.run(second())
    assert seen == [True, True, False]


@pytest.mark.filterwarnings('ignore:coroutine .* was never awaited')  # dispatch() made it for the handler
def test_a_client_that_never_started_has_no_loop():
    client = new_client({})

    @client.event
    async def on_ping():
        pass

    async def main():
        with pytest.raises(AttributeError, match='non-async'):
            client.wait_for('ping')
        with pytest.raises(AttributeError, match='non-async'):
            client.dispatch('ping')
        with pytest.raises(RuntimeError, match='not been properly initialised'):
            await client.wait_until_ready()

    asyncio.run(main())


@pytest.mark.parametrize('call', ['wait_until_ready', 'wait_for', 'dispatch'])
def test_a_loop_that_pauses_keeps_its_client(call):
    """Another event loop runs meanwhile. Then the client starts again in its own, where a task waits for that."""
    client, heard = new_client({}), []

    @client.event
    async def on_ping(number):
        heard.append((number, asyncio.get_running_loop()))

    async def opening():
        async with client:
            pass
        client.clear()

    async def elsewhere():
        if call == 'dispatch':
            client.dispatch('ping', 1)
        else:
            with pytest.raises(RuntimeError, match='different'):
                await asyncio.wait_for(client.wait_for('ping') if call == 'wait_for' else client.wait_until_ready(), 1)

    loop = asyncio.new_event_loop()
    loop.run_until_complete(opening())
    waiting = loop.create_task(client.wait_until_ready())
    loop.run_until_complete(settle())
    asyncio.run(elsewhere())
    assert client.loop is loop
    loop.run_until_complete(client._async_setup_hook())
    client._ready.set()
    loop.run_until_complete(asyncio.wait_for(waiting, 1))
    assert heard == ([(1, loop)] if call == 'dispatch' else [])
    loop.close()


def test_a_loop_that_runs_keeps_its_client():
    """Code in the event loop of another thread doesn't take a cleared client away from its own loop."""
    client = new_client({})

    async def main():
        async with client:
            pass
        client.clear()
        waiting = asyncio.create_task(client.wait_until_ready())
        await settle()
        ready, loop = client._ready, client.loop

        async def elsewhere():
            with pytest.raises(RuntimeError, match='different'):
                await asyncio.wait_for(client.wait_until_ready(), 1)

        await asyncio.to_thread(asyncio.run, elsewhere())
        assert client._ready is ready and client.loop is loop
        waiting.cancel()

    asyncio.run(main())


# ListenerSkipped: with asyncio.eager_task_factory a listener runs inside of dispatch(), and can change the listeners


@pytest.mark.skipif(sys.version_info < (3, 12), reason='asyncio.eager_task_factory is new in Python 3.12')
@with_bot
async def test_listener_that_removes_itself(bot):
    async def once(number):
        heard.append('once')
        bot.remove_listener(once, 'on_ping')

    async def always(number):
        heard.append('always')

    heard = []
    bot.add_listener(once, 'on_ping')
    bot.add_listener(always, 'on_ping')
    asyncio.get_running_loop().set_task_factory(asyncio.eager_task_factory)
    bot.dispatch('ping', 1)
    bot.dispatch('ping', 2)
    assert heard == ['once', 'always', 'always']
    assert bot.handled == [1, 2]


@pytest.mark.parametrize('eager', [False, True])
@with_bot
async def test_listener_that_changes_the_others(bot, eager):
    """An event is for those who were listeners when it came. With eager tasks this was different."""

    async def first(number):
        heard.append('first')
        if number == 1:
            bot.remove_listener(removed, 'on_ping')
            bot.add_listener(added, 'on_ping')

    async def removed(number):
        heard.append('removed')

    async def added(number):
        heard.append('added')

    heard = []
    bot.add_listener(first, 'on_ping')
    bot.add_listener(removed, 'on_ping')
    if eager:
        if sys.version_info < (3, 12):
            pytest.skip('asyncio.eager_task_factory is new in Python 3.12')
        asyncio.get_running_loop().set_task_factory(asyncio.eager_task_factory)
    for number in (1, 2):
        bot.dispatch('ping', number)
        await settle()
    assert heard == ['first', 'removed', 'first', 'added']


# The same bugs in DiscordWebSocket.wait_for(), and BadResult: an error in the function that makes the result


@pytest.mark.parametrize('bug', ['BadResult', 'OwnCancel', 'BadAnswer', 'CancelledAnswer', 'ends another', 'JoinsEvent'])
@on_fake_clock
async def test_socket(d, bug):
    """Another wait of the socket gets its result, and the bot gets the messages after it."""

    def wait(predicate=lambda data: True, result=lambda data: data['content']):
        return d.client.ws.wait_for('MESSAGE_CREATE', predicate, result)

    def predicate(data):
        if bug == 'OwnCancel':
            strange.cancel()
        elif bug == 'BadAnswer':
            return Array()
        elif bug == 'CancelledAnswer':
            raise_cancelled(data)
        elif bug == 'ends another':
            second.cancel()
        elif bug == 'JoinsEvent' and not late:
            late.append(wait())
        return True

    def result(data):
        return 1 / 0 if bug == 'BadResult' else data['content']

    handled, late = [], []

    @d.client.event
    async def on_message(message):
        handled.append(message.content)

    first, strange, second, last = wait(), wait(predicate, result), wait(), wait(lambda data: data['content'] == 'two')
    for content in ('one', 'two'):
        d.api.store.write({'content': content}, 0, str(CHANNEL), author=d.api.user)
        await d.seen()
    outcome = {'BadResult': ZeroDivisionError, 'BadAnswer': ValueError}.get(bug)
    if outcome:
        assert type(strange.exception()) is outcome
    elif bug in ('OwnCancel', 'CancelledAnswer'):
        assert strange.cancelled()
    else:
        assert strange.result() == 'one'
    assert first.result() == 'one' and last.result() == 'two'
    assert second.cancelled() if bug == 'ends another' else second.result() == 'one'
    assert [future.result() for future in late] == (['two'] if bug == 'JoinsEvent' else [])
    assert handled == ['one', 'two']


@pytest.mark.parametrize('error', [KeyboardInterrupt, SystemExit])
@on_fake_clock
async def test_socket_function_that_ends_the_program(d, error):
    def predicate(data):
        raise error

    future = d.client.ws.wait_for('NEVER', predicate)
    with pytest.raises(error):
        await d.client.ws.received_message('{"op": 0, "t": "NEVER", "d": {}}')
    future.cancel()


@on_fake_clock
async def test_socket_asks_only_who_waits(d):
    def predicate(data):
        ended.cancel()
        return True

    asked = []
    own = d.client.ws.wait_for('MESSAGE_CREATE', predicate)
    ended = d.client.ws.wait_for('MESSAGE_CREATE', asked.append)
    other = d.client.ws.wait_for('MESSAGE_DELETE', asked.append)
    d.api.store.write({'content': 'one'}, 0, str(CHANNEL), author=d.api.user)
    await d.seen()
    assert own.result()['content'] == 'one'
    assert asked == []
    other.cancel()


@on_fake_clock
async def test_socket_forgets_waits(d):
    future = d.client.ws.wait_for('NEVER', lambda data: True)
    future.cancel()
    await settle()
    assert not d.client.ws._dispatch_listeners
