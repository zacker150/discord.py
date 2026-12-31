"""Member requests: Guild.chunk, Guild.query_members and the library's own, when sends fail and answers don't come."""

from __future__ import annotations

import asyncio

import pytest

from fakes import clock
from fakes.clock import fake_clock, settle, until
from state_world import BIG, OTHER_SHARD, World, finishes, guild, turns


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


# Requests without an answer


@pytest.mark.parametrize('shards', [None, 1])
@fake_clock
async def test_request_is_lost_and_the_session_resumed(shards):
    async with World(1, shards=shards) as w:
        await w.log_in()
        w.behave(blackhole=True)
        task = w.chunk()
        await settle()
        assert w.requests() == [] and not task.done()
        await w.reconnect()
        await asyncio.sleep(31)
        assert len(w.requests()) == 1
        await w.answer(w.requests()[0])
        assert await finishes(task) and len(task.result()) == 3


@fake_clock
async def test_request_is_refused():
    async with World(1) as w:
        await w.log_in()
        task = w.chunk()
        await settle()
        await w.rate_limited(w.requests()[0], 20.5)
        await asyncio.sleep(20.4)
        assert len(w.requests()) == 1
        await asyncio.sleep(0.2)
        assert len(w.requests()) == 2
        await w.answer(w.requests()[1])
        assert await finishes(task) and len(task.result()) == 3


@fake_clock
async def test_restart_within_30_seconds():
    """The gateway itself refuses the requests of the second start-up. The members come later."""
    async with World(1) as w:
        w.behavior.manual_members = w.wire().conn.manual_members = False
        await w.up(1, members=BIG)
        await asyncio.sleep(10)
        assert w.client.is_ready() and w.client.get_guild(1).get_member(3)
        await w.reopen()
        await w.up(1, members=BIG)
        await asyncio.sleep(10)
        assert w.client.is_ready() and w.client.get_guild(1).get_member(3) is None
        await asyncio.sleep(20)
        assert w.client.get_guild(1).get_member(3)
        refused = [event for event in w.wire().conn.session.events if event['t'] == 'RATE_LIMITED']
        assert len(refused) == 1 and len(w.requests()) == 2


@pytest.mark.parametrize('retry_after', [20, 50])
@pytest.mark.parametrize('then', ['resumed', 'outage'])
@fake_clock
async def test_refused_request_waits_as_long_as_discord_says(then, retry_after):
    """The refusal comes before the send returns. Nothing that happens meanwhile sends the request earlier."""
    async with World(1) as w:
        await w.log_in()
        w.slow_sends(lambda: asyncio.sleep(1))
        task = w.chunk()
        await settle()
        await w.rate_limited(w.requests()[0], retry_after)
        await asyncio.sleep(5)
        if then == 'resumed':
            await w.reconnect()
        else:
            await w.down(1)
            await w.up(1)
        before = len(w.requests())
        await asyncio.sleep(retry_after - 5.1)
        assert len(w.requests()) == before
        await asyncio.sleep(0.2)
        assert len(w.requests()) == before + 1
        await w.answer(w.requests()[-1])
        assert await finishes(task) and len(task.result()) == 3


@fake_clock
async def test_guild_was_unavailable():
    """The guild goes down before it answers."""
    async with World(1) as w:
        await w.log_in()
        task = w.chunk()
        await settle()
        await w.down(1)
        await asyncio.sleep(600)
        await w.up(1, members=BIG)
        await asyncio.sleep(60)
        assert len(w.requests()) == 2
        await w.answer(w.requests()[1])
        assert await finishes(task) and len(task.result()) == 3


@fake_clock
async def test_answer_comes_after_the_resumed():
    """The request did arrive, so it isn't sent again."""
    async with World(1) as w:
        await w.log_in()
        task = w.chunk()
        await settle()
        request = w.requests()[0]
        await w.reconnect()
        await asyncio.sleep(5)
        await w.answer(request)
        await asyncio.sleep(60)
        assert len(task.result()) == 3 and w.requests() == [] and w.state._chunk_requests == {}


@fake_clock
async def test_half_an_answer_is_forgotten():
    """The connection is lost between two chunks. No member is listed twice."""
    async with World(1) as w:
        await w.log_in()
        task = w.chunk()
        await settle()
        old = w.requests()[0]
        await w.answer(old, ids=[1, 2], count=2)
        await w.reconnect()
        await asyncio.sleep(31)
        await w.answer(old, ids=[3], index=1, count=2)  # Too late
        assert not task.done()
        await w.answer(w.requests()[0], ids=[1, 2], count=2)
        await w.answer(w.requests()[0], ids=[3], index=1, count=2)
        assert sorted(m.id for m in task.result()) == [1, 2, 3]


@fake_clock
async def test_request_on_the_new_connection():
    """It was sent before the RESUMED, but on the connection that is resumed."""
    async with World(1) as w:
        await w.log_in()
        w.next(hold={'RESUMED'})
        await w.wire().abort()
        await until(lambda: w.server.wires[-1].held)
        await settle()
        task = w.chunk()
        await settle()
        assert len(w.requests()) == 1 and w.seen['resumed'] == 0
        await w.wire().release()
        await asyncio.sleep(60)
        assert len(w.requests()) == 1 and w.seen['resumed'] == 1
        await w.answer(w.requests()[0])
        assert await finishes(task)


@fake_clock
async def test_at_most_one_request_in_30_seconds():
    """Discord's limit for each guild holds, however often the connection is lost."""
    async with World(1) as w:
        await w.log_in()
        w.chunk()
        await settle()
        for _ in range(20):
            await w.reconnect()
            await asyncio.sleep(1.4)  # 28 s in total
            assert w.requests() == []
        await asyncio.sleep(3)
        assert len(w.requests()) == 1


@pytest.mark.parametrize('event', ['guild is back', 'resumed', 'both'])
@fake_clock
async def test_at_most_one_request_in_30_seconds_during_a_send(event):
    """The write buffer is full, so the send takes long, although Discord may have the request already."""
    async with World(1) as w:
        await w.log_in()
        w.slow_sends(lambda: asyncio.sleep(25))
        task = w.chunk()
        await asyncio.sleep(5)
        old = list(w.requests())
        assert len(old) == 1
        if event != 'guild is back':
            await w.reconnect()
            old = []
        if event != 'resumed':
            await w.down(1)
            await w.up(1, members=BIG)
        await asyncio.sleep(24)
        assert w.requests() == old
        await asyncio.sleep(2)
        assert len(w.requests()) == len(old) + 1
        await w.answer(w.requests()[-1])
        assert await finishes(task) and len(task.result()) == 3


@pytest.mark.parametrize('replaced', [False, True])
@fake_clock
async def test_slow_send_does_not_delay_the_next_one(replaced):
    """The 30 seconds begin with the write. If somebody has replaced send(), only its end is known."""
    async with World(1) as w:
        await w.log_in()
        w.slow_sends(lambda: asyncio.sleep(25))
        if replaced:
            w.ws().send = w.ws().socket.send_str
        w.chunk()
        await asyncio.sleep(31)
        await w.reconnect()
        await asyncio.sleep(1)
        assert len(w.requests()) == (0 if replaced else 1)
        await asyncio.sleep(24)
        assert len(w.requests()) == 1


@fake_clock
async def test_send_that_fails_does_not_delay_the_next_one():
    async with World(1) as w:
        await w.log_in()
        w.behave(broken=True)
        first = w.chunk()
        assert await finishes(first) and isinstance(first.exception(), ConnectionResetError)
        await w.reconnect()
        w.chunk()
        await settle()
        assert len(w.requests()) == 1


@fake_clock
async def test_other_shards_do_not_ask_again():
    async with World(1, OTHER_SHARD, shards=2) as w:
        await w.log_in()
        w.chunk(1), w.chunk(OTHER_SHARD)
        await settle()
        assert len(w.requests(0)) == 1 and len(w.requests(1)) == 1
        await w.reconnect(0)
        await asyncio.sleep(60)
        assert len(w.requests(0)) == 1 and len(w.requests(1)) == 1
        await w.reconnect(1)
        await asyncio.sleep(60)
        assert len(w.requests(0)) == 1 and len(w.requests(1)) == 1


@fake_clock
async def test_held_send_moves_to_the_new_connection():
    """The rate limiter of the old connection held it back when the connection was lost."""
    async with World(1) as w:
        await w.log_in()
        w.use_up_rate_limit()
        task = w.chunk()
        await settle()
        assert w.requests() == []
        await w.reconnect()
        await settle()
        assert len(w.requests()) == 1
        await w.answer(w.requests()[0])
        assert await finishes(task)


@fake_clock
async def test_query_members_is_not_sent_again():
    """It has a timeout instead."""
    async with World(1) as w:
        await w.log_in()
        task = asyncio.create_task(w.client.get_guild(1).query_members('a'))
        await settle()
        await w.reconnect()
        await asyncio.sleep(60)
        assert w.requests() == [] and isinstance(task.exception(), asyncio.TimeoutError)


@fake_clock
async def test_connection_is_down_when_a_request_is_due_again():
    async with World(1) as w:
        await w.log_in()
        task = w.chunk()
        await settle()
        await w.rate_limited(w.requests()[0], 10)
        w.behave(broken=True)
        assert await finishes(task) and isinstance(task.exception(), ConnectionResetError)
        await w.reconnect()
        task = w.chunk()
        await settle()
        await w.answer(w.requests()[0])
        assert await finishes(task) and len(task.result()) == 3


@pytest.mark.parametrize('change', ['opcode', 'nonce', 'no nonce', 'guild', 'twice', 'query'])
@fake_clock
async def test_details_of_rate_limited(change):
    async with World(1) as w:
        await w.log_in()
        guild = w.client.get_guild(1)
        task = asyncio.create_task(guild.query_members('a') if change == 'query' else guild.chunk())
        await settle()
        data = {'opcode': 8, 'retry_after': 5.0, 'meta': {'guild_id': '1', 'nonce': w.requests()[0]['nonce']}}
        again = change in ('no nonce', 'twice')
        if change == 'nonce':
            data['meta']['nonce'] = 'another'
        elif change == 'no nonce':
            del data['meta']['nonce']
        elif change == 'guild':
            data['meta']['guild_id'] = '7'
        for _ in range(2 if change == 'twice' else 1):
            if change == 'opcode':
                # Discord documents no other opcode, so the gateway doesn't send this
                w.handle({'op': 0, 't': 'RATE_LIMITED', 's': None, 'd': {**data, 'opcode': 4, 'meta': {}}})
            else:
                w.wire().conn.session.emit('RATE_LIMITED', data)
        await w.flush()
        await asyncio.sleep(10)
        assert len(w.requests()) == 1 + again
        if change == 'query':
            with pytest.raises(asyncio.TimeoutError):
                await task
        else:
            await w.answer(w.requests()[-1])
            assert await finishes(task)


# Requests of the library itself, which the callers of Guild.chunk can join


@fake_clock
async def test_only_the_caller_gets_the_error_of_a_failed_send():
    """The start-up and a caller of chunk() wait for the same members. The start-up needs them after the RESUMED."""
    async with World(1) as w:
        await settle()
        w.behave(broken=True)
        w.gateway.available(guild(1, BIG))
        w.arrive_now()
        first = w.chunk()
        await settle()
        assert isinstance(first.exception(), ConnectionResetError)
        w.next(hello_gate=asyncio.Event(), hold={'RESUMED'})
        await w.wire().abort()
        await settle()
        second = w.chunk()  # While the connection is down
        await settle()
        assert isinstance(second.exception(), ConnectionResetError)
        wire = w.server.wires[-1]
        wire.plan.hello_gate.set()
        await until(lambda: wire.held)
        await settle()
        third = w.chunk()  # Before the RESUMED
        await settle()
        assert len(w.requests()) == 1
        await wire.release()
        await asyncio.sleep(1)
        assert w.seen['resumed'] == 1 and len(w.requests()) == 1 and w.count('ready') == 0
        await w.answer(w.requests()[0])
        await asyncio.sleep(10)
        assert len(third.result()) == 3 and w.client.is_ready() and w.count('guild_available', 1) == 1


@fake_clock
async def test_new_session_after_a_failed_send():
    async with World(1, guild_ready_timeout=8) as w:  # The new session comes before the client waits for the members
        w.behave(broken=True)
        await w.up(1, members=BIG)
        await w.new_session()
        await w.up(1, members=BIG)
        assert len(w.requests()) == 1
        await w.answer(w.requests()[0])
        await asyncio.sleep(20)
        assert w.client.is_ready() and w.count('guild_available', 1) == 1 and w.state._chunk_requests == {}


@fake_clock
async def test_bot_is_removed_while_chunk_waits():
    async with World(1) as w:
        await w.log_in()
        task = w.chunk()
        await settle()
        await w.answer(w.requests()[0], ids=[1, 2], count=2)
        await w.gone(1)
        await w.answer(w.requests()[0], ids=[3], index=1, count=2)
        assert await finishes(task) and [m.id for m in task.result()] == [1, 2]
        assert w.state._chunk_requests == {}


@fake_clock
async def test_no_request_for_a_removed_guild():
    """The ready task hasn't seen the guild yet when the bot is removed from it."""
    async with World(1) as w:
        await settle()
        w.gateway.available(guild(1, BIG))
        w.gateway.delete(1, outage=False)
        w.arrive_now()
        await asyncio.sleep(10)
        assert w.requests() == [] and w.state._chunk_requests == {} and w.client.is_ready()


@fake_clock
async def test_close_while_chunk_waits():
    async with World(1) as w:
        await w.log_in()
        task = w.chunk()
        await settle()
        await w.answer(w.requests()[0], ids=[1, 2], count=2)
        await w.client.close()
        assert await finishes(task) and [m.id for m in task.result()] == [1, 2]


@pytest.mark.parametrize('kind', ['close', 'ready', 'removed'])
def test_requests_end_at_any_moment(kind):
    """Something ends all requests. Nobody waits forever, and nothing is left."""

    async def main(ticks):
        async with World(1) as w:
            await w.log_in()
            if kind == 'ready':  # The client has logged in again, but its READY isn't there yet
                w.next(hold={'READY'})
                w.wire().conn.signal(9, False)
                await w.server.flush()
                await until(lambda: w.server.wires[-1].held)
                await settle()
            w.slow_sends(lambda: asyncio.sleep(0.001))
            guild = w.client.get_guild(1)
            tasks = [w.chunk(), w.chunk(), asyncio.create_task(guild.query_members('a'))]
            await turns(ticks)
            if kind == 'close':
                await w.client.close()
            elif kind == 'ready':
                await w.wire().release()
            else:
                w.gateway.delete(1, outage=False)
                await w.server.flush()
            done, pending = await asyncio.wait(tasks, timeout=29)
            for task in done:
                assert isinstance(task.exception(), (type(None), ConnectionResetError))
            assert not pending
            assert not [request for request in w.state._chunk_requests.values() if request.waiters]

    for ticks in range(1, 13):
        clock.run(main(ticks))


@fake_clock
async def test_overridden_close():
    """A subclass that asks for members in close() before it calls the library's close()."""
    async with World(1) as w:
        await w.log_in()
        close = w.client.close

        async def overridden():
            waiting = w.chunk()
            await settle()
            await close()
            await waiting

        w.client.close = overridden
        assert await finishes(asyncio.create_task(w.client.close()), 5)
        w.client.close = close


@fake_clock
async def test_chunk_after_close():
    async with World(1) as w:
        await w.log_in()
        await w.client.close()
        task = w.chunk()
        assert await finishes(task) and isinstance(task.exception(), ConnectionResetError)
        assert w.state._chunk_requests == {}


@fake_clock
async def test_guild_loads_as_the_client_closes():
    """The last event before the end. The library's request fails, and isn't kept for a RESUMED that can't come."""
    async with World() as w:
        await w.log_in()
        w.behave(hold={'GUILD_CREATE'})
        await w.join(7, BIG)
        (event,) = w.wire().held
        close = w.client.http.close

        async def close_http():
            await close()
            w.handle(event)

        w.client.http.close = close_http
        await w.client.close()
        w.client.http.close = close
        assert w.client.get_guild(7)
        await asyncio.sleep(60)
        assert w.state._chunk_requests == {}


@fake_clock
async def test_chunk_between_close_and_clear():
    """The rate limiter holds a request that was made after close()."""
    async with World(1) as w:
        await w.log_in()
        await w.client.close()
        w.use_up_rate_limit()
        task = w.chunk()
        await settle()
        w.client.clear()
        assert await finishes(task, 1) and w.state._chunk_requests == {}


@fake_clock
async def test_query_members_leaves_no_request():
    async with World(1) as w:
        await w.log_in()
        guild = w.client.get_guild(1)
        with pytest.raises(asyncio.TimeoutError):
            await guild.query_members('a')
        cancelled = asyncio.create_task(guild.query_members('a'))
        await settle()
        cancelled.cancel()
        await settle()
        w.behave(broken=True)
        with pytest.raises(ConnectionResetError):
            await guild.query_members('a')
        assert w.state._chunk_requests == {}
