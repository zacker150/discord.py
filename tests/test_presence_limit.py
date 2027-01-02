"""Discord takes 5 changes of the presence in 20 seconds from each session, and ignores more without a word.

The fake does the same, as measured in specs/discord-behaviour.md. The rules are those of
specs/gateway-limiter/PresenceLimiter.tla.
"""

from __future__ import annotations

import asyncio
import gc
import random
import weakref

import aiohttp
import pytest

import discord
from fakes.clock import fake_clock, settle
from state_world import World, finishes

both_clients = pytest.mark.parametrize('shards', [None, 1])
OTHER = 1 << 22  # A guild of shard 1


def now():
    return asyncio.get_running_loop().time()


def call(w, name, **options):
    return asyncio.create_task(w.client.change_presence(activity=discord.Game(str(name)), **options))


async def change(w, name, **options):
    """Start a call, and let it get as far as it can."""
    task = call(w, name, **options)
    await settle()
    return task


async def fill(w, n=5, **options):
    """Use up the five changes, or some of them."""
    for i in range(n):
        await w.client.change_presence(activity=discord.Game(f'fill {i}'), **options)


def seen(w, shard=0):
    """What others see of the bot."""
    presence = w.wire(shard).conn.session.presence  # None until the first change
    return presence and presence['activities'][0]['name']


def assert_shown(w, name, guild=1, shard=0):
    assert (seen(w, shard), w.client.get_guild(guild).me.activity) == (str(name), discord.Game(str(name)))


def sent(w, shard=0):
    return [d['activities'][0]['name'] for d in w.wire(shard).conn.data(3)]


@both_clients
@fake_clock
async def test_six_quick_changes(shards):
    """What was lost on the real Discord: five changes at once, and a sixth."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        start = now()
        for i in range(1, 7):
            await w.client.change_presence(activity=discord.Game(str(i)))
            assert_shown(w, i)
            assert now() - start == (20.5 if i == 6 else 0)


@both_clients
@fake_clock
async def test_steady_changes_all_arrive(shards):
    """One call after the other, so none is overtaken. Discord's 20 seconds begin anew at a time that the client doesn't know."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        pauses = random.Random(1)
        for i in range(200):
            await asyncio.sleep(pauses.choice([0, 0, 1, 3, 7, 21]))
            await w.client.change_presence(activity=discord.Game(str(i)))
            assert_shown(w, i)


@both_clients
@fake_clock
async def test_only_the_last_one_that_waits_is_sent(shards):
    async with World(1, shards=shards) as w:
        await w.log_in()
        await fill(w)
        start, ends = now(), []
        calls = []
        for i in range(10):
            calls.append(await change(w, i))
            calls[-1].add_done_callback(lambda _: ends.append(now() - start))
            await asyncio.sleep(1)
        assert not ends
        await asyncio.gather(*calls)
        assert ends == [20.5] * 10
        assert sent(w)[5:] == ['9']
        assert_shown(w, 9)


@both_clients
@fake_clock
async def test_last_one_is_cancelled(shards):
    """The one before it is the last one again."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        await fill(w)
        calls = [await change(w, i) for i in range(4)]
        for i in (3, 1):
            calls[i].cancel()
        await settle()
        assert [c.done() for c in calls] == [False, True, False, True]
        assert await finishes(calls[2], 21) and calls[0].done()
        assert_shown(w, 2)


@both_clients
@fake_clock
async def test_last_one_is_cancelled_when_it_has_its_turn(shards):
    """It waits for the limit on all messages then. The one before it is still there."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        await fill(w)
        first, last = await change(w, 'first'), await change(w, 'last')
        await asyncio.sleep(10)
        w.use_up_rate_limit()
        await asyncio.sleep(20)
        assert not first.done() and not last.done()
        last.cancel()
        assert await finishes(first, 60) and last.cancelled()
        assert_shown(w, 'first')


@both_clients
@fake_clock
async def test_all_are_cancelled(shards):
    async with World(1, shards=shards) as w:
        await w.log_in()
        await fill(w)
        for task in [await change(w, i) for i in range(3)]:
            task.cancel()
        await asyncio.sleep(30)
        assert len(sent(w)) == 5
        start = now()
        await w.client.change_presence(activity=discord.Game('later'))
        assert now() == start
        assert_shown(w, 'later')


@both_clients
@fake_clock
async def test_last_one_is_cancelled_after_it_was_sent(shards):
    """aiohttp waits for its buffer. The calls before it still get to know how that ends."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        await fill(w)
        first, last = await change(w, 'first'), await change(w, 'last')

        release = asyncio.Event()

        async def stuck(wire):
            if wire.conn.received[-1]['op'] == 3:
                await release.wait()

        w.behave(intercept=stuck)
        await asyncio.sleep(21)
        assert not first.done() and not last.done()
        last.cancel()
        await settle()
        assert not first.done() and last.cancelled()
        release.set()
        await first
        assert sent(w)[5:] == ['last']


@both_clients
@fake_clock
async def test_change_that_waited_is_overtaken_during_its_send(shards):
    """Discord has both, but the send of the first one returns last. The library knows which one is the later one."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        await fill(w)
        first = await change(w, 'first')
        release = asyncio.Event()

        async def stuck(wire):
            if sent(w)[-1] == 'first':
                await release.wait()

        w.behave(intercept=stuck)
        await asyncio.sleep(21)
        await w.client.change_presence(activity=discord.Game('second'))
        assert not first.done()
        release.set()
        await first
        assert_shown(w, 'second')


@both_clients
@fake_clock
async def test_last_one_fails(shards, monkeypatch):
    async with World(1, shards=shards) as w:
        await w.log_in()
        await fill(w)
        calls = [await change(w, i) for i in range(3)]

        async def broken(data):
            raise OSError('broken')

        monkeypatch.setattr(w.ws().socket, 'send_str', broken)
        await asyncio.sleep(21)
        assert [str(c.exception()) for c in calls] == ['broken'] * 3
        assert w.client.get_guild(1).me.activity == discord.Game('fill 4')


@both_clients
@fake_clock
async def test_client_is_closed(shards):
    """The wait ends at once with the error of a send."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        await fill(w)
        start = now()
        calls = [await change(w, i) for i in range(3)]
        await w.client.close()
        await settle()
        assert now() == start
        for task in calls:
            assert type(task.exception()) is aiohttp.ClientConnectionResetError
        await w.reopen()
        await w.log_in()
        start = now()
        await fill(w)
        assert now() == start


@fake_clock
async def test_shard_is_disconnected():
    async with World(1, OTHER, shards=2) as w:
        await w.log_in()
        await fill(w)
        waiting = await change(w, 'waiting', shard_id=1)
        await w.client.get_shard(1).disconnect()
        await settle()
        assert isinstance(waiting.exception(), ConnectionResetError)
        with pytest.raises(ConnectionResetError):
            await w.client.change_presence(shard_id=1)
        await w.client.get_shard(1).connect()
        await w.until(lambda: w.seen['connect'] == 3)
        start = now()
        await fill(w, shard_id=1)
        assert now() == start


class SlowTranslator(discord.app_commands.Translator):
    async def unload(self):
        await asyncio.sleep(3)

    async def translate(self, string, locale, context):
        return None


@both_clients
@fake_clock
async def test_calls_while_the_client_cleans_up(shards):
    """close() first lets voice clients and the translator finish. The connection still works then."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        await w.client._connection.set_translator(SlowTranslator())
        await fill(w, n=4)
        closing = asyncio.create_task(w.client.close())
        await asyncio.sleep(1)
        await w.client.change_presence(activity=discord.Game('fifth'))
        assert seen(w) == 'fifth'
        sixth = await change(w, 'sixth')
        start = now()
        assert not sixth.done() and not closing.done()
        await closing
        with pytest.raises(aiohttp.ClientConnectionResetError):
            await sixth
        with pytest.raises(ConnectionResetError):
            await w.client.change_presence()
        assert now() == start + 2
        await w.reopen()
        await w.log_in()
        await w.client.change_presence(activity=discord.Game('again'))
        assert_shown(w, 'again')


async def ends(w, turns, shard=0):
    """A call so many turns of the event loop later either works or raises."""
    for _ in range(turns):
        await asyncio.sleep(0)
    task = call(w, 'late', shard_id=shard) if w.shards else call(w, 'late')
    assert await finishes(task), 'the call never ends'
    assert task.exception() is None or isinstance(task.exception(), ConnectionResetError)


@pytest.mark.parametrize('turns', range(12))
@both_clients
@fake_clock
async def test_call_during_close(shards, turns):
    async with World(1, shards=shards) as w:
        await w.log_in()
        closing = asyncio.create_task(w.client.close())
        await ends(w, turns)
        await closing


@pytest.mark.parametrize('turns', range(6))
@fake_clock
async def test_call_during_disconnect(turns):
    async with World(1, OTHER, shards=2) as w:
        await w.log_in()
        shard = w.client.get_shard(1)
        closing = asyncio.create_task(shard.disconnect())
        await ends(w, turns, 1)
        await closing
        with pytest.raises(ConnectionResetError):
            await w.client.change_presence(shard_id=1)


@pytest.mark.parametrize('how', ['connect', 'reconnect'])
@fake_clock
async def test_call_right_after_a_shard_connects_again(how):
    """The shard isn't logged in yet, so the change waits for that."""
    async with World(1, OTHER, shards=2) as w:
        await w.log_in()
        await fill(w, shard_id=1)
        waiting = await change(w, 'waiting', shard_id=1)
        shard = w.client.get_shard(1)
        if how == 'connect':
            await shard.disconnect()
        connects = w.seen['connect']
        w.next(hold={'READY'})
        await getattr(shard, how)()
        with pytest.raises(ConnectionResetError):
            await waiting
        calls = [await change(w, i, shard_id=1) for i in range(3)]
        assert not any(task.done() for task in calls)
        await w.wire(1).release()
        await w.until(lambda: w.seen['connect'] > connects)
        await asyncio.gather(*calls)
        assert sent(w, 1) == ['2']


@both_clients
@fake_clock
async def test_closed_while_a_change_waits_for_the_limit_on_all_messages(shards):
    async with World(1, shards=shards) as w:
        errors = []
        asyncio.get_running_loop().set_exception_handler(lambda _, context: errors.append(context))
        await w.log_in()
        w.use_up_rate_limit()
        calls = [await change(w, i) for i in range(2)]
        ws, start = w.ws(), now()
        await w.client.close()
        await settle()
        assert [type(task.exception()) for task in calls] == [aiohttp.ClientConnectionResetError] * 2 and now() == start
        assert not ws._rate_limiter.lock.locked()  # Nobody waits for it any more
        await asyncio.sleep(120)
        assert not errors


@both_clients
@fake_clock
async def test_closed_limiter_sends_nothing(shards):
    """The socket is closed a little later, and the limit on all messages can end just then."""
    async with World(1, shards=shards) as w:
        errors = []
        asyncio.get_running_loop().set_exception_handler(lambda _, context: errors.append(context))
        await w.log_in()
        w.use_up_rate_limit()
        waiting = await change(w, 'waiting')
        w.ws()._presence_limiter.close()
        with pytest.raises(ConnectionResetError):
            await waiting
        await asyncio.sleep(120)
        assert not sent(w) and not errors


@both_clients
@fake_clock
async def test_closed_between_two_connections(shards):
    """A change waits for the next connection, and there will be none."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        await fill(w)
        waiting = await change(w, 'waiting')
        w.next(hold={10})
        wires = len(w.server.wires)
        await w.wire().abort()
        await w.until(lambda: len(w.server.wires) > wires)
        assert not waiting.done()
        attempts = [t for t in asyncio.all_tasks() if t.get_coro().__name__ == 'from_client']
        await w.client.close()
        # Before Python 3.12 wait_for() runs the attempt in a task, and nobody reads its exception if close() comes first
        await asyncio.gather(*attempts, return_exceptions=True)
        with pytest.raises(ConnectionResetError):
            await waiting


@both_clients
@pytest.mark.parametrize('debug', [False, True])
@fake_clock
async def test_newest_one_goes_out_after_the_limit_on_all_messages(shards, debug):
    """Also if an earlier one had its turn when it was called."""
    async with World(1, shards=shards, enable_debug_events=debug) as w:
        await w.log_in()
        w.use_up_rate_limit()
        calls = []
        for i in range(3):
            calls.append(await change(w, i))
            await asyncio.sleep(5)
        await asyncio.gather(*calls)
        assert sent(w) == ['2']
        assert_shown(w, 2)
        assert len(w.ws()._presence_limiter.sent) == 1


@both_clients
@fake_clock
async def test_call_in_the_moment_in_which_a_change_has_its_turn(shards):
    """There is room for one, and the earlier call is about to take it."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        await fill(w)
        first = await change(w, 'first')
        await asyncio.sleep(20.5)
        await asyncio.gather(first, w.client.change_presence(activity=discord.Game('second')))
        assert sent(w)[5:] in (['second'], ['first', 'second'])
        assert_shown(w, 'second')


@fake_clock
async def test_lost_connection_is_forgotten():
    """Also if its last change is still the last one of all. With shards, their last error remembers it."""
    async with World(1) as w:
        await w.log_in()
        await w.client.change_presence(activity=discord.Game('last'))
        old = weakref.ref(w.ws())
        await w.reconnect()
        await settle()
        gc.collect()
        assert w.ws() is not None and old() is None


async def drop(w, how):
    """The connection ends, and the session is resumed on another one."""
    if how == 'lost':
        return await w.reconnect()
    resumed = w.seen['resumed']
    w.wire().conn.signal(7, None)
    await w.server.flush()
    await w.until(lambda: w.seen['resumed'] > resumed)


@both_clients
@pytest.mark.parametrize('how', ['lost', 'asked to reconnect'])
@fake_clock
async def test_resumed_session_goes_on_counting(shards, how):
    async with World(1, shards=shards) as w:
        await w.log_in()
        start = now()
        await fill(w)
        await asyncio.sleep(2)
        await drop(w, how)
        assert now() - start < 10
        await w.client.change_presence(activity=discord.Game('sixth'))
        assert now() == start + 20.5
        assert_shown(w, 'sixth')


@both_clients
@pytest.mark.parametrize('how', ['lost', 'asked to reconnect'])
@fake_clock
async def test_waiting_change_goes_out_after_the_resume(shards, how):
    async with World(1, shards=shards) as w:
        await w.log_in()
        start = now()
        await fill(w)
        calls = [await change(w, i) for i in range(3)]
        await asyncio.sleep(2)
        await drop(w, how)
        await settle()
        assert now() - start < 10 and not any(task.done() for task in calls)
        await asyncio.gather(*calls)
        assert now() == start + 20.5
        assert sent(w) == ['2']
        assert_shown(w, 2)


@both_clients
@fake_clock
async def test_new_session_counts_afresh(shards):
    """Changes that wait go out as soon as the new session is there."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        start = now()
        await fill(w)
        calls = [await change(w, i) for i in range(3)]
        await w.new_session()
        await asyncio.gather(*calls)
        assert now() - start < 10 and sent(w) == ['2']
        await w.up(1)
        for i in range(4):
            await w.client.change_presence(activity=discord.Game(str(i)))
        assert now() - start < 10
        assert_shown(w, 3)
        sixth = await change(w, 'sixth')
        assert not sixth.done()
        await sixth
        assert_shown(w, 'sixth')


@both_clients
@fake_clock
async def test_refused_resume_counts_afresh(shards):
    async with World(1, shards=shards) as w:
        await w.log_in()
        await fill(w)
        waiting = await change(w, 'waiting')
        w.next(login=9)
        logins = w.seen['connect']
        await w.wire().abort()
        await w.until(lambda: w.seen['connect'] > logins)
        start = now()
        await waiting
        for i in range(4):
            await w.client.change_presence(activity=discord.Game(str(i)))
        assert now() == start
        assert sent(w) == ['waiting', '0', '1', '2', '3'] and seen(w) == '3'


@both_clients
@fake_clock
async def test_call_before_the_session_is_resumed(shards):
    """The connection is there, but Discord hasn't accepted the login yet."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        old = w.ws()
        w.next(hold={'RESUMED'})
        await w.wire().abort()
        await w.until(lambda: w.ws() is not old and w.server.wires[-1].held)
        early = await change(w, 'early')
        assert not early.done() and not w.server.wires[-1].conn.data(3)
        await w.server.wires[-1].release()
        await early
        assert_shown(w, 'early')


@both_clients
@fake_clock
async def test_call_without_a_connection(shards):
    """It raises at once. One that has waited since before goes on waiting."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        await fill(w)
        waiting = await change(w, 'waiting')
        old, wires = w.ws(), len(w.server.wires)
        w.next(hold={10})  # HELLO. The library has no connection before that
        await w.wire().abort()
        await w.until(lambda: len(w.server.wires) > wires)
        start = now()
        with pytest.raises(ConnectionResetError):
            await w.client.change_presence(activity=discord.Game('late'))
        assert now() == start and w.ws() is old and not waiting.done()
        await w.server.wires[-1].release()
        await waiting
        assert_shown(w, 'waiting')


@both_clients
@fake_clock
async def test_sent_before_the_first_ready(shards):
    """READY comes while the send is still under way. It is the same connection."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        await w.reopen(hold={'READY'})
        release = asyncio.Event()

        async def slow(wire):
            await release.wait()

        w.behave(intercept=slow)
        early = await change(w, 'early')
        assert seen(w) == 'early' and not early.done()
        connects = w.seen['connect']
        await w.wire().release()
        await w.until(lambda: w.seen['connect'] > connects)
        await w.up(1)
        release.set()
        await early
        assert_shown(w, 'early')


@both_clients
@fake_clock
async def test_over_before_the_first_ready(shards):
    """These belong to the new session, unlike those of an earlier one. So READY changes nothing."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        await w.reopen(hold={'READY'})
        start, connects = now(), w.seen['connect']
        await fill(w)
        assert seen(w) == 'fill 4' and w.seen['connect'] == connects
        await w.wire().release()
        await w.until(lambda: w.seen['connect'] > connects)
        await w.up(1)
        assert_shown(w, 'fill 4')
        await w.client.change_presence(activity=discord.Game('sixth'))
        assert now() == start + 20.5
        assert_shown(w, 'sixth')


@both_clients
@pytest.mark.parametrize('waits', [False, True])
@pytest.mark.parametrize('resumed', [False, True])
@fake_clock
async def test_send_ends_after_its_connection(shards, waits, resumed):
    """Without a later call. Nobody knows whether Discord got this one, and a new session starts without it."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        await w.client.change_presence(activity=discord.Game('before'))
        if waits:
            await fill(w, 4)
        before = w.client.get_guild(1).me.activity
        release = asyncio.Event()

        async def slow(wire):
            if wire.conn.received[-1]['op'] == 3:
                await release.wait()

        w.behave(intercept=slow)
        last = await change(w, 'last')
        await asyncio.sleep(21)
        assert seen(w) == 'last' and not last.done()
        if resumed:
            await w.reconnect()
        else:
            await w.new_session()
            await w.log_in()
            before = w.client.get_guild(1).me.activity
        release.set()
        await last
        assert w.client.get_guild(1).me.activity == before != discord.Game('last')


@both_clients
@fake_clock
async def test_connection_is_lost_while_a_change_waits_for_the_limit_on_all_messages(shards):
    """It has its turn then. The next connection has a limit of its own, so it goes out there at once."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        w.use_up_rate_limit()
        start = now()
        waiting = await change(w, 'waiting')
        await asyncio.sleep(2)
        await w.reconnect()
        await waiting
        assert now() - start < 10
        assert_shown(w, 'waiting')
        for i in range(4):
            await w.client.change_presence(activity=discord.Game(str(i)))
        assert now() - start < 10


@both_clients
@fake_clock
async def test_change_whose_send_fails_counts(shards, monkeypatch):
    """Discord can have it nevertheless."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        start = now()
        socket = w.ws().socket
        send_str = socket.send_str

        async def broken(data):
            await send_str(data)
            raise ConnectionResetError('broken')

        for i in range(5):
            monkeypatch.setattr(socket, 'send_str', broken)
            with pytest.raises(ConnectionResetError, match='broken'):
                await w.client.change_presence(activity=discord.Game(str(i)))
        await w.reconnect()
        await w.client.change_presence(activity=discord.Game('sixth'))
        assert now() == start + 20.5
        assert_shown(w, 'sixth')


@both_clients
@fake_clock
async def test_other_messages_go_on(shards):
    async with World(1, shards=shards) as w:
        await w.log_in()
        await fill(w)
        waiting = await change(w, 'waiting')
        start = now()
        for _ in range(50):
            await w.ws().request_chunks(1, 'u', limit=1)
        assert now() == start and not waiting.done() and len(w.requests()) == 50
        await waiting


@both_clients
@fake_clock
async def test_counted_when_it_is_written(shards):
    """The first change waits for a minute because of other messages. Discord's 20 seconds begin when it arrives."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        w.use_up_rate_limit()
        await w.client.change_presence(activity=discord.Game('first'))
        start = now()
        for i in range(4):
            await w.client.change_presence(activity=discord.Game(str(i)))
        assert now() == start
        await w.client.change_presence(activity=discord.Game('sixth'))
        assert now() == start + 20.5
        assert_shown(w, 'sixth')


@both_clients
@fake_clock
async def test_cancelled_before_it_is_written_does_not_count(shards):
    async with World(1, shards=shards) as w:
        await w.log_in()
        w.use_up_rate_limit()
        task = await change(w, 'cancelled')
        task.cancel()
        await asyncio.sleep(60)
        start = now()
        await fill(w)
        assert now() == start
        assert_shown(w, 'fill 4')


@both_clients
@fake_clock
async def test_timer_that_ends_early(shards, monkeypatch):
    """The timers of an event loop can be a little early, by the resolution of its clock."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        await fill(w)
        start, loop = now(), asyncio.get_running_loop()
        later, early = loop.call_later, iter([0.015])
        monkeypatch.setattr(loop, 'call_later', lambda delay, *args, **kw: later(delay - next(early, 0), *args, **kw))
        await w.client.change_presence(activity=discord.Game('sixth'))
        assert now() - start == pytest.approx(20.5)
        assert_shown(w, 'sixth')


@both_clients
@fake_clock
async def test_debug_events(shards):
    """A client with these has another method for sending."""
    async with World(1, shards=shards, enable_debug_events=True) as w:
        await w.log_in()
        await fill(w)
        calls = [await change(w, i) for i in range(3)]
        await asyncio.gather(*calls)
        assert sent(w)[5:] == ['2']
        assert_shown(w, 2)


@both_clients
@fake_clock
async def test_own_send(shards, monkeypatch):
    """Somebody has replaced send(), and it goes around the limit on all messages."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        monkeypatch.setattr(w.ws(), 'send', w.ws().socket.send_str)
        await fill(w)
        calls = [await change(w, i) for i in range(3)]
        await asyncio.gather(*calls)
        assert sent(w)[5:] == ['2']
        assert_shown(w, 2)


@both_clients
@fake_clock
async def test_own_send_that_starts_a_task(shards, monkeypatch):
    """It returns before anything is written. The task sends what it was given."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        send, tasks = w.ws().send, []

        async def later(data):
            tasks.append(asyncio.create_task(send(data)))

        monkeypatch.setattr(w.ws(), 'send', later)
        await fill(w)
        for name in ('first', 'second'):
            await (await change(w, name))
            await asyncio.sleep(21)
        await asyncio.gather(*tasks)
        assert sent(w)[5:] == ['first', 'second']
        assert_shown(w, 'second')


@both_clients
@fake_clock
async def test_own_send_that_takes_long(shards, monkeypatch):
    """A change that comes meanwhile is sent after it."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        send_str = w.ws().socket.send_str

        async def slow(data):
            await asyncio.sleep(1)
            await send_str(data)

        monkeypatch.setattr(w.ws(), 'send', slow)
        await fill(w)
        calls = [await change(w, i) for i in range(3)]
        await asyncio.sleep(21 - 5)
        calls += [await change(w, i) for i in range(3, 5)]
        await asyncio.gather(*calls)
        assert sent(w)[5:] == ['2', '4']
        assert_shown(w, 4)


@fake_clock
async def test_each_shard_has_its_own_limit():
    async with World(1, OTHER, shards=2) as w:
        await w.log_in()
        await fill(w, shard_id=0)
        start = now()
        await fill(w, shard_id=1)
        assert now() == start
        await w.client.change_presence(activity=discord.Game('sixth'))
        assert now() == start + 20.5
        for shard, guild in enumerate((1, OTHER)):
            assert_shown(w, 'sixth', guild, shard)


@fake_clock
async def test_last_call_wins_on_every_shard():
    """The earlier call waits at shard 0. When it gets to shard 1, the later call was there first."""
    async with World(1, OTHER, shards=2) as w:
        await w.log_in()
        await fill(w, shard_id=0)
        calls = [await change(w, name) for name in ('earlier', 'later')]
        await asyncio.gather(*calls)
        for shard, guild in enumerate((1, OTHER)):
            assert_shown(w, 'later', guild, shard)
        assert sent(w, 1) == ['later']


@fake_clock
async def test_last_call_is_cancelled_while_the_others_wait_for_its_send():
    """They go on to the next shard together. There the last one of them is first."""
    async with World(1, OTHER, shards=2) as w:
        await w.log_in()
        await fill(w, shard_id=0)
        calls = [await change(w, i) for i in range(3)]
        release = asyncio.Event()

        async def stuck(wire):
            await release.wait()

        w.behave(intercept=stuck)
        await asyncio.sleep(21)
        assert seen(w) == '2' and not any(task.done() for task in calls)
        calls[2].cancel()
        await settle()
        release.set()
        await asyncio.gather(*calls[:2])
        assert sent(w, 1) == ['1']


@pytest.mark.parametrize('cancel', [False, True])
@fake_clock
async def test_earlier_call_comes_late_to_a_shard_where_the_later_one_waits(cancel):
    async with World(1, OTHER, shards=2) as w:
        await w.log_in()
        await fill(w, shard_id=0)
        await asyncio.sleep(10)
        await fill(w, shard_id=1)
        earlier = await change(w, 'earlier')
        later = await change(w, 'later', shard_id=1)
        await asyncio.sleep(11)
        assert seen(w) == 'earlier' and not earlier.done() and not later.done()
        if cancel:
            later.cancel()
        assert await finishes(earlier, 10)
        assert_shown(w, 'earlier' if cancel else 'later', OTHER, 1)
        assert len(sent(w, 1)) == 6


@pytest.mark.parametrize('waits', [False, True])
@fake_clock
async def test_earlier_call_comes_late_to_a_shard_where_the_later_one_failed(waits, monkeypatch):
    """Nobody sees either of them there, so both calls raise the error."""
    async with World(1, OTHER, shards=2) as w:
        await w.log_in()
        if waits:
            await fill(w, shard_id=1)
            await asyncio.sleep(5)
        await fill(w, shard_id=0)
        earlier = await change(w, 'earlier')

        async def broken(data):
            raise ConnectionResetError('broken')

        with monkeypatch.context() as patch:
            patch.setattr(w.ws(1).socket, 'send_str', broken)
            with pytest.raises(ConnectionResetError, match='broken'):
                await w.client.change_presence(activity=discord.Game('later'), shard_id=1)
        assert not earlier.done()
        with pytest.raises(ConnectionResetError, match='broken'):
            await earlier
        assert_shown(w, 'earlier')
        assert seen(w, 1) == ('fill 4' if waits else None)


@pytest.mark.parametrize('waits', [False, True])
@pytest.mark.parametrize('end', ['seen', 'fails', 'cancelled'])
@fake_clock
async def test_earlier_call_comes_late_to_a_shard_where_the_later_one_is_being_sent(waits, end, monkeypatch):
    async with World(1, OTHER, shards=2) as w:
        await w.log_in()
        if waits:
            await fill(w, shard_id=1)
            await asyncio.sleep(0.5)
        await fill(w, shard_id=0)
        earlier = await change(w, 'earlier')
        await asyncio.sleep(0 if waits else 20)
        socket = w.ws(1).socket
        send_str = socket.send_str

        async def slow(data):
            if end != 'fails':
                await send_str(data)
            await asyncio.sleep(2)
            if end == 'fails':
                raise ConnectionResetError('broken')

        with monkeypatch.context() as patch:
            patch.setattr(socket, 'send_str', slow)
            later = await change(w, 'later', shard_id=1)
            await asyncio.sleep(21 if waits else 1)
            assert seen(w) == 'earlier' and not earlier.done() and not later.done()
            if end == 'cancelled':
                later.cancel()
            await asyncio.wait([earlier, later])
        if end == 'fails':
            assert str(earlier.exception()) == str(later.exception()) == 'broken'
        else:
            assert earlier.exception() is None and seen(w, 1) == 'later'
            assert later.cancelled() == (end == 'cancelled')


@fake_clock
async def test_cancelled_call_fails_in_the_background(monkeypatch):
    """Its own task is gone, so only the late call gets the error."""
    async with World(1, OTHER, shards=2) as w:
        errors = []
        asyncio.get_running_loop().set_exception_handler(lambda _, context: errors.append(context))
        await w.log_in()
        await fill(w, shard_id=1)
        await asyncio.sleep(0.5)
        await fill(w, shard_id=0)
        earlier = await change(w, 'earlier')

        async def broken(data):
            await asyncio.sleep(2)
            raise ConnectionResetError('broken')

        with monkeypatch.context() as patch:
            patch.setattr(w.ws(1).socket, 'send_str', broken)
            later = await change(w, 'later', shard_id=1)
            await asyncio.sleep(21)
            later.cancel()
            with pytest.raises(ConnectionResetError, match='broken'):
                await earlier
        await settle()
        assert later.cancelled() and not errors


@fake_clock
async def test_late_call_is_cancelled_while_the_later_one_is_being_sent(monkeypatch):
    """That ends only the late call."""
    async with World(1, OTHER, shards=2) as w:
        await w.log_in()
        await fill(w, shard_id=0)
        earlier = await change(w, 'earlier')
        await asyncio.sleep(20)
        socket = w.ws(1).socket
        send_str = socket.send_str

        async def slow(data):
            await send_str(data)
            await asyncio.sleep(2)

        with monkeypatch.context() as patch:
            patch.setattr(socket, 'send_str', slow)
            later = await change(w, 'later', shard_id=1)
            await asyncio.sleep(1)
            assert seen(w) == 'earlier'
            earlier.cancel()
            await later
        assert earlier.cancelled()
        assert_shown(w, 'later', OTHER, 1)


@both_clients
@fake_clock
async def test_session_that_goes_on_after_a_failed_login_goes_on_counting(shards):
    """The library asked for a new session, and didn't get it. Discord still counts the changes of the old one."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        session, start = w.wire().conn.session, now()
        await fill(w)
        wires = len(w.server.wires)
        await w.reconnect(failed_login=True)
        logins = [[m['op'] for m in wire.conn.received if m['op'] in (2, 6)] for wire in w.server.wires[wires:]]
        assert (w.wire().conn.session, logins) == (session, [[2], [6]])
        await w.client.change_presence(activity=discord.Game('sixth'))
        assert now() == start + 20.5
        assert_shown(w, 'sixth')


@both_clients
@fake_clock
async def test_new_session_after_a_failed_login_starts_a_new_count(shards):
    """The failed login changes nothing, and the next one does."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        await fill(w)
        w.next(login=9)  # Discord doesn't want that session any more, and not the first login after it
        w.next(login=4000)
        connects = w.seen['connect']
        await w.wire().abort()
        await w.until(lambda: w.seen['connect'] > connects)
        await w.up(1)
        start = now()
        await fill(w)
        assert now() == start
        assert_shown(w, 'fill 4')


@both_clients
@pytest.mark.parametrize('seed', range(40))
@fake_clock
async def test_random_calls(shards, seed):
    """Whenever a call is over, others see its presence or a later one. In the end they see the last one that wasn't cancelled."""
    rng = random.Random(seed)
    async with World(1, shards=shards) as w:
        await w.log_in()
        tasks, earlier = {}, set()  # Calls that were over when the last session ended
        shown = -1

        def check():
            nonlocal shown
            name = seen(w)
            assert name is None or int(name) >= shown, 'an older presence has replaced a newer one'
            shown = -1 if name is None else int(name)
            finished = [i for i, task in tasks.items() if task.done() and not task.cancelled() and i not in earlier]
            assert all(task.exception() is None for i, task in tasks.items() if i in finished)
            assert shown >= max(finished, default=-1), 'a call is over, and Discord has lost its presence'

        for i in range(120):
            what = rng.random()
            if what < 0.5:
                tasks[i] = await change(w, i)
            elif what < 0.7 and (running := [t for t in tasks.values() if not t.done()]):
                # Mostly the last one
                (running[-1] if rng.random() < 0.7 else rng.choice(running)).cancel()
            elif what < 0.72:
                w.use_up_rate_limit()
            elif what < 0.75:
                await w.reconnect(failed_login=what < 0.73)
            elif what < 0.76:
                earlier = {i for i, task in tasks.items() if task.done()}
                shown = -1
                await w.new_session()
                await w.up(1)
            else:
                await asyncio.sleep(rng.choice([0, 0.5, 2, 6]))
            await settle()
            check()
        await asyncio.wait(tasks.values())
        check()
        last = max(i for i, task in tasks.items() if not task.cancelled())
        if last in earlier:
            assert seen(w) is None  # Gone with its session
        else:
            assert_shown(w, last)
