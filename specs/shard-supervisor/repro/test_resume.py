"""Where a shard resumes, and how long it waits before that or before a new session."""

import discord.shard

import pytest

from harness import running, setup, until
from test_shard_supervisor import bug, is_up, works


def record_pauses(monkeypatch, bot, clock):
    """Returns the pauses that shard 0 asks for. Its backoff always takes the longest one."""
    clock.delay = 0
    bot.get_shard(0)._parent._backoff._randfunc = lambda low, high: high
    pauses, sleep = [], discord.shard.asyncio.sleep

    async def record(delay):
        pauses.append(delay)
        await sleep(delay)

    monkeypatch.setattr(discord.shard.asyncio, 'sleep', record)
    return pauses


def record_addresses(bot):
    connect, dialled = bot.http.ws_connect, []

    async def ws_connect(url, **kwargs):
        dialled.append('the resume URL' if '/resume/' in url else 'the default gateway')
        return await connect(url, **kwargs)

    bot.http.ws_connect = ws_connect
    return dialled


@works
async def test_a_session_keeps_its_resume_url_after_a_failed_attempt(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        dialled = record_addresses(bot)
        server.refuse = True  # The gateway answers 503 for a moment.
        before = server.attempts
        await server.live(1)[0].drop()
        await setup(lambda: server.attempts > before + 1, 'no attempt')
        server.refuse = False
        await setup(lambda: is_up(server, bot, 1), 'shard 1 is not back')
        for later in range(3):  # Much later, Discord asks shard 1 to reconnect, as it does every few hours.
            server.resumes.clear(), server.identifies.clear(), dialled.clear()
            connection = server.live(1)[0]
            await connection.send(7)
            await setup(lambda: not connection.live and is_up(server, bot, 1), 'shard 1 did not reconnect')
            assert server.resumes == ['session-1'] and server.identifies == []
            assert dialled == ['the resume URL'], f'reconnect {later + 1} after the outage: the RESUME went to {dialled}'


@bug('DeadResumeUrl')
async def test_a_dead_resume_url_is_tried_once_per_reconnect(monkeypatch):
    async with running(monkeypatch) as (server, bot, _, task):
        dialled = record_addresses(bot)
        server.drop_resumes_of = {1}
        for _ in range(3):
            dialled.clear()
            connection = server.live(1)[0]
            await connection.send(7)
            await setup(lambda: not connection.live, 'shard 1 did not drop')
            await until(lambda: is_up(server, bot, 1), lambda: f'shard 1 is not back after {len(dialled)} attempts')
            assert dialled == ['the resume URL', 'the default gateway']


@bug('NoBackoff')
async def test_a_resume_that_is_dropped_again_and_again_backs_off(monkeypatch):
    async with running(monkeypatch, shards=1) as (server, bot, clock, task):
        pauses = record_pauses(monkeypatch, bot, clock)
        before = server.attempts
        server.drop_logins = 1000
        await server.live(0)[0].send(7)
        await setup(lambda: server.attempts > before + 10, 'no attempts')
        assert pauses[:9] == [2**n for n in range(1, 10)], f'Discord drops each connection. Pauses: {pauses} s'


async def check_refused_after_an_outage(monkeypatch, before_hello):
    async with running(monkeypatch, shards=1) as (server, bot, clock, task):
        pauses = record_pauses(monkeypatch, bot, clock)
        server.refuse = True
        before = server.attempts
        await server.live(0)[0].drop()
        await setup(lambda: server.attempts > before + 12, 'no attempts')  # Six failed attempts or more.
        await setup(lambda: clock.asleep, 'no pause')
        during = len(pauses)
        # Discord is back, and the session is gone.
        if before_hello:
            server.drop_before_hello, server.drop_code = 1, 4009
        else:
            server.forget_sessions = True
        server.refuse = False
        await setup(lambda: task.done() or is_up(server, bot, 0), 'shard 0 is not back')
        assert not task.done(), f'connect() raised {task.exception()!r}'
        assert server.identifies[1:] == [0]
        late = pauses[during:]
        assert sum(late) <= 5, f'Discord refused the session, and the shard slept {late} s before its IDENTIFY'


@works
async def test_a_refused_session_does_not_cost_the_backoff_of_the_outage(monkeypatch):
    await check_refused_after_an_outage(monkeypatch, before_hello=False)


@bug('ReconnectErrorKillsBot')
async def test_a_session_refused_before_hello_does_not_cost_the_backoff_of_the_outage(monkeypatch):
    await check_refused_after_an_outage(monkeypatch, before_hello=True)


async def check_refused_again_and_again(monkeypatch, before_hello):
    async with running(monkeypatch, shards=1) as (server, bot, clock, task):
        pauses = record_pauses(monkeypatch, bot, clock)
        before = server.attempts
        if before_hello:
            server.drop_before_hello, server.drop_code = 1000, 4009
        else:
            server.forget_sessions = server.refuse_identifies = True
        await server.live(0)[0].send(7)
        await setup(lambda: server.attempts > before + 11, 'no attempts')
        assert len(pauses) >= 10, f'{server.attempts - before} attempts, with pauses of {pauses} s'
        # The first is for the session, which was worth a RESUME. The others are for new sessions.
        assert 1 <= pauses[0] <= 5, f'after the refused session the shard slept {pauses[0]} s'
        assert pauses[1:10] == [2**n for n in range(1, 10)], f'Discord refuses each new session. Pauses: {pauses} s'


@bug('NoBackoff')
async def test_a_new_session_that_is_refused_again_and_again_backs_off(monkeypatch):
    await check_refused_again_and_again(monkeypatch, before_hello=False)


@bug('NoBackoff')
async def test_a_new_session_that_is_refused_before_hello_again_and_again_backs_off(monkeypatch):
    await check_refused_again_and_again(monkeypatch, before_hello=True)


@pytest.mark.parametrize('payload', [(7, None), (9, False)], ids=['RECONNECT', 'INVALID_SESSION'])
def test_a_connection_that_worked_is_replaced_without_a_pause(monkeypatch, payload):
    @works
    async def test(monkeypatch):
        async with running(monkeypatch, shards=1) as (server, bot, clock, task):
            pauses = record_pauses(monkeypatch, bot, clock)
            for request in [(7, None), payload]:  # The second connection has resumed the session of the first.
                connection = server.live(0)[0]
                await connection.send(*request)
                await setup(lambda: not connection.live and is_up(server, bot, 0), 'shard 0 is not back')
            assert pauses == [], f'the shard slept {pauses} s'

    test(monkeypatch)
