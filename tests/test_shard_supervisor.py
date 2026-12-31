"""How AutoShardedClient keeps its shards connected, against a fake Discord. Grouped by the bug that a test is for."""

import asyncio
import sys
import threading

import aiohttp
import pytest
import pytest_asyncio

import discord
from discord import app_commands

from fake_gateway_server import (
    DEFAULT,
    HEARTBEAT,
    IDENTIFY,
    INVALID_SESSION,
    RECONNECT,
    RESUME,
    RESUME_HOST,
    FakeGateway,
    ShardedClient,
    accept,
    drop,
    ended,
    invalidate,
    refuse_login,
    settle,
    silent,
    until,
)


@pytest_asyncio.fixture
async def gateway(monkeypatch):
    async with FakeGateway.run(monkeypatch) as gateway:
        yield gateway


class Bot(ShardedClient):
    """Counts its close() calls and remembers its events. A shard in `held` stays in before_identify_hook at its gate."""

    def __init__(self, **options):
        super().__init__(**options)
        self.closes = 0
        self.held = {}
        self.seen = []

    async def close(self):
        self.closes += 1
        await super().close()

    async def before_identify_hook(self, shard_id, *, initial=False):
        if shard_id in self.held:
            await self.held[shard_id]()

    async def on_shard_connect(self, shard_id):
        self.seen.append(('connect', shard_id))

    async def on_shard_resumed(self, shard_id):
        self.seen.append(('resumed', shard_id))

    async def on_shard_disconnect(self, shard_id):
        self.seen.append(('disconnect', shard_id))


def shard_of(gateway, connection):
    """The shard that logged in on this connection."""
    if connection.login == IDENTIFY:
        return connection.data(IDENTIFY)[0]['shard'][0]
    session = connection.data(RESUME)[0]['session_id']
    return next(
        shard_of(gateway, first)
        for first in gateway.connections
        if first.login == IDENTIFY and first.session is not None and first.session.id == session
    )


def live(gateway, shard):
    """The open connections on which this shard is logged in."""
    return [c for c in gateway.connections if c.open and c.session is not None and shard_of(gateway, c) == shard]


def logins(gateway, first=0):
    """What each connection from this one on sent to log in, and for which shard."""
    return [(c.login, shard_of(gateway, c)) for c in gateway.connections[first:] if c.login is not None]


def is_up(gateway, client, shard):
    info = client.get_shard(shard)
    return info is not None and not info.is_closed() and info._parent.ws._logged_in and len(live(gateway, shard)) == 1


async def up(gateway, client, *shards, task=None):
    """Wait until these shards are connected. If the client stops instead, raise what stopped it."""
    await until(
        lambda: all(is_up(gateway, client, shard) for shard in shards) or (task is not None and task.done()),
        f'shards {shards} to be up, there was {gateway.history}',
    )
    if task is not None and task.done():
        task.result()
        pytest.fail('start() returned')


async def started(gateway, shards=2, cls=Bot, reconnect=True, **options):
    """A client whose shards are all up. gateway.connections has the first connection of each shard, in order."""
    client = gateway.client(cls, shard_count=shards, **options)
    task, _ = await gateway.connected(client, reconnect=reconnect)
    await up(gateway, client, *range(shards))
    client.seen.clear()
    return client, task


async def close(client):
    await ended(asyncio.create_task(client.close()), 'close()')


async def closed(client, task):
    await close(client)
    await ended(task, 'start() to return')


def reopen(gateway, client, **options):
    """clear() a closed client and start it again."""
    client.clear()
    return gateway.start(client, **options)


def held_until(gate, then=accept):
    """Say nothing until the gate opens."""

    async def plan(connection):
        await gate()
        await then(connection)

    return plan


def forget_launch_errors(gateway):
    """The library logs each failed launch attempt as an error. Returns how many there were."""
    launches = [error for error in gateway.errors if error.startswith('Failed to connect for shard_id')]
    gateway.errors[:] = [error for error in gateway.errors if error not in launches]
    return len(launches)


class Cleanup(app_commands.Translator):
    def __init__(self, run):
        self.run = run

    async def translate(self, string, locale, context):
        return None

    async def unload(self):
        await self.run()


async def clean_up_with(client, run):
    """Await run() while the client closes, before its shards are closed."""
    await app_commands.CommandTree(client).set_translator(Cleanup(run))


class SlowConnector(aiohttp.TCPConnector):
    """Stays at a gate while the HTTP session closes. The shards are closed by then, and the session can't be used."""

    def __init__(self, gate):
        super().__init__(limit=0)
        self.gate = gate

    async def close(self, **options):
        closing = super().close(**options)
        await self.gate()
        await closing


def fail_sends_of(monkeypatch, client, shard, error):
    """Raise this error when the shard sends something on the connection that it has now."""

    async def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(client.get_shard(shard)._parent.ws.socket, 'send_str', fail)


async def wait_for_close_frame(gateway, monkeypatch, client, shard):
    """Make the closing of this shard last until Discord's end is aborted. Returns that connection.

    aiohttp waits for Discord's close frame only if nothing reads the connection. So the shard gets stuck in a reply.
    """
    gate, connection = gateway.gate(), live(gateway, shard)[0]

    async def stall(*args, **kwargs):
        await gate()

    monkeypatch.setattr(client.get_shard(shard)._parent.ws.socket, 'send_str', stall)
    await connection.send(HEARTBEAT)
    await gate.reached()
    connection.stop_reading()
    return connection


# ReconnectErrorKillsBot: the client stops if Discord drops a connection before HELLO


@pytest.mark.asyncio
async def test_attempt_that_is_dropped_before_hello_is_repeated(gateway):
    client, task = await started(gateway)
    gateway.plans = [None, drop(4000)]
    gateway.connections[1].abort()

    await gateway.connection(4, login=True)
    await up(gateway, client, 0, 1, task=task)
    assert len(live(gateway, 0)) == 1
    await closed(client, task)


@pytest.mark.parametrize('call', ['connect', 'reconnect'])
@pytest.mark.asyncio
async def test_user_call_that_is_dropped_before_hello_is_repeated(gateway, call):
    client, task = await started(gateway)
    shard = client.get_shard(1)
    await shard.disconnect()
    gateway.plans = [drop(4000)]

    await getattr(shard, call)()
    await gateway.connection(4, login=True)
    await up(gateway, client, 0, 1, task=task)
    await closed(client, task)


# ConcurrentConnects: a shard gets two connections


@pytest.mark.asyncio
async def test_two_calls_open_one_connection(gateway):
    client, task = await started(gateway)
    shard, gate = client.get_shard(0), gateway.gate()
    await shard.disconnect()
    gateway.hosts[DEFAULT] = held_until(gate)

    calls = [asyncio.create_task(shard.connect()) for _ in range(2)]
    await gate.reached()
    await settle()
    gate.open()
    for call in calls:
        await ended(call, 'connect()')
    await up(gateway, client, 0, 1, task=task)
    assert len(gateway.connections) == 3
    await closed(client, task)


@pytest.mark.asyncio
async def test_call_during_an_automatic_reconnect_opens_no_connection(gateway):
    client, task = await started(gateway)
    gate = gateway.gate()
    gateway.hosts[RESUME_HOST] = held_until(gate)
    gateway.connections[0].abort()
    await gate.reached()

    call = asyncio.create_task(client.get_shard(0).connect())
    await settle()
    gate.open()
    await ended(call, 'connect()')
    await up(gateway, client, 0, 1, task=task)
    assert len(gateway.connections) == 3
    await closed(client, task)


# LockWaitIgnoresClose: start() goes on after close() while a call of the user connects a shard


@pytest.mark.asyncio
async def test_close_ends_start_while_a_call_connects_the_shard(gateway):
    client, task = await started(gateway)
    busy, hook = gateway.gate(), gateway.gate()
    gateway.plans = [held_until(busy)]
    gateway.connections[1].abort()
    await busy.reached()
    await gateway.connections[0].send(INVALID_SESSION, False)  # an IDENTIFY has a hook, a RESUME doesn't
    await until(client.get_shard(0).is_closed, 'shard 0 to be lost')
    await settle()

    # The call has the lock of shard 0 when the client gets to the shard
    client.held[0] = hook
    call = asyncio.create_task(client.get_shard(0).connect())
    await hook.reached()
    busy.open()
    await up(gateway, client, 1, task=task)
    await settle()

    await closed(client, task)
    assert not call.done()
    hook.open()
    await ended(call, 'connect()')


@pytest.mark.parametrize('steps', range(5))
@pytest.mark.asyncio
async def test_start_that_is_cancelled_while_it_locks_a_shard_gives_the_lock_back(gateway, steps):
    client, task = await started(gateway)
    lock = client.get_shard(0)._parent._lock
    locking = asyncio.create_task(client._lock_shard(client.get_shard(0)._parent))
    for _ in range(steps):
        await asyncio.sleep(0)
    if locking.done():
        lock.release()  # that is the caller's part
    else:
        locking.cancel()
    await settle()
    assert not lock.locked()
    await closed(client, task)


@pytest.mark.parametrize('steps', [None, 1, 2, 3], ids=['open', 'closes 1', 'closes 2', 'closes 3'])
@pytest.mark.asyncio
async def test_start_that_is_cancelled_while_a_call_connects_the_shard_takes_no_lock(gateway, steps):
    client, task = await started(gateway)
    lock = client.get_shard(0)._parent._lock
    async with lock:
        locking = asyncio.create_task(client._lock_shard(client.get_shard(0)._parent))
        await settle()
        assert not locking.done()
        if steps is not None:
            closing = asyncio.create_task(client.close())
            for _ in range(steps):
                await asyncio.sleep(0)
        locking.cancel()
        await settle()
        assert locking.done()
        assert lock.locked()
    if steps is not None:
        await ended(closing, 'close()')
    await settle()
    assert not lock.locked()
    await closed(client, task)


# StaleEvent: an old event replaces a healthy connection, or brings back a shard that the user disconnected


async def with_a_stale_event(gateway):
    """Shard 0 is lost while the client is busy with shard 1, and the user connects it first.

    Returns the client, its start() and the gate that lets the client go on.
    """
    client, task = await started(gateway, 3)
    gate = gateway.gate()
    gateway.plans = [held_until(gate)]
    gateway.connections[1].abort()
    await gate.reached()
    gateway.connections[0].abort()
    await until(client.get_shard(0).is_closed, 'shard 0 to be lost')
    await settle()
    await client.get_shard(0).connect()
    await up(gateway, client, 0, task=task)
    return client, task, gate


async def let_it_go_on(gateway, client, task, gate):
    """The client has seen every event of shard 0 once it has connected shard 2, which asks for it last."""
    await gateway.connections[2].send(RECONNECT)
    await until(lambda: not gateway.connections[2].open, 'shard 2 to leave')
    gate.open()
    await up(gateway, client, 1, task=task)
    await until(lambda: logins(gateway).count((RESUME, 2)) == 1, 'shard 2 to resume')
    await up(gateway, client, 2, task=task)


@pytest.mark.asyncio
async def test_old_event_does_not_replace_a_healthy_connection(gateway):
    client, task, gate = await with_a_stale_event(gateway)
    before = live(gateway, 0)
    await let_it_go_on(gateway, client, task, gate)
    assert live(gateway, 0) == before
    assert len(gateway.connections) == 6
    await closed(client, task)


@pytest.mark.asyncio
async def test_old_event_does_not_undo_a_disconnect(gateway):
    client, task, gate = await with_a_stale_event(gateway)
    await client.get_shard(0).disconnect()
    await let_it_go_on(gateway, client, task, gate)
    assert client.get_shard(0).is_closed()
    assert len(gateway.connections) == 6
    await closed(client, task)


# SwallowedCancel: cancelling start() does nothing while a shard is connected again


@pytest.mark.parametrize('first', [[], [None]], ids=['at once', 'after a failed attempt'])
@pytest.mark.asyncio
async def test_start_can_be_cancelled_while_a_shard_reconnects(gateway, first):
    client, task = await started(gateway)
    gate = gateway.gate()
    gateway.plans = [*first, held_until(gate)]
    gateway.connections[0].abort()
    await gate.reached()

    task.cancel()
    await until(task.done, 'start() to end')
    assert task.cancelled()
    gate.open()
    await close(client)


# CancelledCallLosesShard: a shard stays down after a call for it was cancelled


@pytest.mark.parametrize('call', ['connect', 'reconnect'])
@pytest.mark.asyncio
async def test_cancelled_call_does_not_lose_the_shard(gateway, call):
    client, task = await started(gateway)
    shard, gate = client.get_shard(0), gateway.gate()
    if call == 'connect':
        await shard.disconnect()
    gateway.plans = [held_until(gate)]

    waiting = asyncio.create_task(getattr(shard, call)())
    await gate.reached()
    waiting.cancel()
    await until(waiting.done, 'the call to end')
    assert waiting.cancelled()
    await up(gateway, client, 0, 1, task=task)
    gate.open()
    await closed(client, task)


@pytest.mark.asyncio
async def test_cancelled_call_does_not_cut_a_pause_short(gateway):
    # Shard 0 is lost while the client waits for shard 1. So it already asks for an attempt when the call is cancelled
    client, task = await started(gateway)
    gates = [gateway.gate() for _ in range(2)]
    gateway.plans = [held_until(gate) for gate in gates]
    gateway.connections[1].abort()
    await gates[0].reached()
    gateway.connections[0].abort()
    await until(client.get_shard(0).is_closed, 'shard 0 to be lost')
    await settle()
    call = asyncio.create_task(client.get_shard(0).connect())
    await gates[1].reached()
    call.cancel()
    await until(call.done, 'the call to end')

    gateway.delay = 1000.0
    gateway.hosts[DEFAULT] = gateway.hosts[RESUME_HOST] = None
    gateway.history.clear()
    gates[0].open()
    await until(lambda: 'pause' in gateway.history, 'a pause')
    await settle()
    assert len(gateway.history) == 2  # one attempt and its pause
    gates[1].open()
    await closed(client, task)


# BackoffInSupervisor: the pause of one shard holds up all others, and the end of start()


async def with_a_shard_in_a_pause(gateway):
    """Shard 1 waits before its next attempt."""
    client, task = await started(gateway)
    gateway.delay = 1000.0
    gateway.plans = [None]
    gateway.connections[1].abort()
    await until(lambda: 'pause' in gateway.history, 'a pause')
    await settle()
    return client, task


@pytest.mark.asyncio
async def test_pause_of_one_shard_does_not_delay_another(gateway):
    client, task = await with_a_shard_in_a_pause(gateway)
    await gateway.connections[0].send(RECONNECT)
    await gateway.connection(3, login=True)
    await up(gateway, client, 0, task=task)
    assert gateway.history.count('pause') == 1
    assert client.get_shard(1).is_closed()
    await closed(client, task)


@pytest.mark.asyncio
async def test_close_ends_the_pause_of_a_shard(gateway):
    client, task = await with_a_shard_in_a_pause(gateway)
    await closed(client, task)


@pytest.mark.parametrize('error', [None, OSError('no network')], ids=['cut off', 'raises'])
@pytest.mark.asyncio
async def test_attempt_that_fails_after_close_leaves_no_pause_behind(gateway, error):
    client, task = await started(gateway)
    gate = client.held[0] = gateway.gate()

    async def hook(shard_id, *, initial=False):
        await gate()
        if error is not None:
            raise error

    client.before_identify_hook = hook
    gateway.delay = 1000.0
    await gateway.connections[0].send(INVALID_SESSION, False)
    await gate.reached()
    await close(client)
    gate.open()
    await ended(task, 'start() to return')
    await settle()
    assert 'pause' not in gateway.history


# LaunchIgnoresClose: start() goes on after close() if a shard can't be launched


@pytest.mark.parametrize('answer', [None, 503, drop(4000)], ids=['no answer', '503', 'dropped'])
@pytest.mark.asyncio
async def test_close_ends_the_launch(gateway, answer):
    gateway.hosts[DEFAULT] = answer
    client = gateway.client(Bot, shard_count=2)
    task = gateway.start(client)
    await until(lambda: forget_launch_errors(gateway), 'a failed attempt')
    await settle()

    # Without another second passing: the client is in the pause before the next attempt
    await close(client)
    await settle()
    assert task.done()
    task.result()
    assert gateway.history == [DEFAULT]


@pytest.mark.asyncio
async def test_close_ends_a_launch_that_waits_for_discord(gateway):
    gate = gateway.gate()
    gateway.hosts[DEFAULT] = held_until(gate)
    client = gateway.client(Bot, shard_count=2)
    task = gateway.start(client)
    await gate.reached()

    await close(client)
    gate.open()
    await ended(task, 'start() to return')
    assert gateway.history == [DEFAULT]


# CancelledCloseStopsHalfway: a caller of close() that is cancelled stops the closing


@pytest.mark.asyncio
async def test_closing_goes_on_when_a_caller_is_cancelled(gateway):
    client, task = await started(gateway)
    gate = gateway.gate()
    await clean_up_with(client, gate)
    first = asyncio.create_task(client.close())
    await gate.reached()
    first.cancel()
    await until(first.done, 'the first close() to end')
    assert first.cancelled()
    gate.open()

    await closed(client, task)
    await until(lambda: not any(c.open for c in gateway.connections), 'the shards to close')
    assert [c.close_code for c in gateway.connections] == [1000, 1000]


@pytest.mark.asyncio
async def test_closing_goes_on_when_a_caller_is_cancelled_while_the_shards_close(gateway, monkeypatch):
    client, task = await started(gateway)
    connection = await wait_for_close_frame(gateway, monkeypatch, client, 0)
    first = asyncio.create_task(client.close())
    await until(lambda: not gateway.connections[1].open, 'shard 1 to close')
    first.cancel()
    await until(first.done, 'the first close() to end')
    assert not task.done()

    connection.abort()
    await ended(task, 'start() to return')
    await closed(client, task)


# CloseWaitsForItself: close() never ends if a cleanup calls it. The fix for CancelledCloseStopsHalfway alone would cause it


@pytest.mark.parametrize('method', ['close', 'connect'])
@pytest.mark.asyncio
async def test_cleanup_calls_the_client(gateway, method):
    client, task = await started(gateway)
    await clean_up_with(client, lambda: getattr(client, method)())
    await closed(client, task)
    await until(lambda: not any(c.open for c in gateway.connections), 'the shards to close')
    assert [c.close_code for c in gateway.connections] == [1000, 1000]


# DeadResumeUrl: a shard dials a dead resume URL forever, and never the default gateway


@pytest.mark.parametrize('answer', [drop(4000), refuse_login(4000)], ids=['before HELLO', 'after RESUME'])
@pytest.mark.asyncio
async def test_dead_resume_url_costs_one_attempt_per_reconnect(gateway, answer):
    client, task = await started(gateway)
    gateway.hosts[RESUME_HOST] = answer
    connection = gateway.connections[1]
    for number in (4, 6, 8):
        gateway.history.clear()
        await connection.send(RECONNECT)
        connection = await gateway.connection(number, login=True)
        await up(gateway, client, 0, 1, task=task)
        assert (connection.login, shard_of(gateway, connection)) == (RESUME, 1)
        assert [step for step in gateway.history if step != 'pause'] == [RESUME_HOST, DEFAULT]
    await closed(client, task)


# ResumeUrlForgotten: a session that was resumed at the default gateway never goes back to its resume URL


async def reconnected(gateway, client, connection, task):
    """Discord asks the shard to reconnect. Returns its next connection."""
    number, shard = len(gateway.connections) + 1, shard_of(gateway, connection)
    await connection.send(RECONNECT)
    connection = await gateway.connection(number, login=True)
    await up(gateway, client, shard, task=task)
    return connection


@pytest.mark.asyncio
async def test_session_keeps_its_resume_url_after_a_failed_attempt(gateway):
    client, task = await started(gateway)
    gateway.plans = [drop(4000)]
    await gateway.connections[1].send(RECONNECT)
    connection = await gateway.connection(4, login=True)
    await up(gateway, client, 0, 1, task=task)
    assert (connection.path, connection.login) == (DEFAULT, RESUME)

    for _ in range(3):
        connection = await reconnected(gateway, client, connection, task)
        assert (connection.path, connection.login) == (RESUME_HOST, RESUME)
    await closed(client, task)


@pytest.mark.asyncio
async def test_session_keeps_its_resume_url_after_a_fallback_was_dropped(gateway):
    client, task = await started(gateway, 1)
    # The resume URL answers 503, and the new session that the shard then asks for doesn't start
    gateway.plans = [503, refuse_login(4000)]
    await gateway.connections[0].send(RECONNECT)
    connection = await gateway.connection(3, login=True)
    await up(gateway, client, 0, task=task)
    assert connection.login == RESUME

    connection = await reconnected(gateway, client, connection, task)
    assert (connection.path, connection.login) == (RESUME_HOST, RESUME)
    await closed(client, task)


# NoBackoff: a shard reconnects with no pause if Discord accepts connections but drops each one


def steps(gateway):
    """What the shards did, without the addresses that they dialled."""
    return [step if 'pause' in step else 'attempt' for step in gateway.history]


@pytest.mark.parametrize(
    'answer, first_pause',
    [
        (drop(4000), 'pause'),
        (refuse_login(4000), 'pause'),
        # Discord has given the session up. A new one can follow soon, but has to back off if it is refused too
        (invalidate, 'short pause'),
        (drop(4009), 'short pause'),
    ],
    ids=['drops', 'refuses', 'invalidates', 'has no session'],
)
@pytest.mark.asyncio
async def test_pause_after_each_attempt_that_did_not_log_in(gateway, answer, first_pause, caplog):
    caplog.set_level('INFO', logger='discord.shard')
    client, task = await started(gateway)
    gateway.plans = [answer] * 3
    gateway.history.clear()
    await gateway.connections[1].send(RECONNECT)

    await gateway.connection(6, login=True)
    await up(gateway, client, 0, 1, task=task)
    assert steps(gateway) == ['attempt', first_pause, 'attempt', 'pause', 'attempt', 'pause', 'attempt']
    messages = [message for message in caplog.messages if message.startswith('Attempting a reconnect for shard ID 1 in')]
    assert len(messages) == 3
    await closed(client, task)


@pytest.mark.parametrize('answer', [invalidate, drop(4009)], ids=['after RESUME', 'before HELLO'])
@pytest.mark.asyncio
async def test_refused_session_does_not_add_to_the_pauses_of_an_outage(gateway, answer):
    client, task = await started(gateway, 1)
    gateway.hosts[DEFAULT] = gateway.hosts[RESUME_HOST] = None
    gateway.connections[0].abort()
    await until(lambda: gateway.history.count('pause') >= 6, 'failed attempts')
    gateway.plans = [answer]
    gateway.hosts[DEFAULT] = gateway.hosts[RESUME_HOST] = accept

    await until(lambda: len(gateway.sessions) == 2, 'a new session')
    await up(gateway, client, 0, task=task)
    assert steps(gateway)[-4:] == ['pause', 'attempt', 'short pause', 'attempt']
    await closed(client, task)


@pytest.mark.asyncio
async def test_pause_when_the_network_resets_each_attempt(gateway, monkeypatch):
    client, task = await started(gateway, 1)
    dial, failures = client.http.ws_connect, [ConnectionResetError(54, 'reset')] * 3

    async def flaky(*args, **kwargs):
        if failures:
            raise failures.pop()
        return await dial(*args, **kwargs)

    monkeypatch.setattr(client.http, 'ws_connect', flaky)
    gateway.history.clear()
    await gateway.connections[0].send(RECONNECT)
    await gateway.connection(2, login=True)
    await up(gateway, client, 0, task=task)
    assert steps(gateway) == ['pause', 'pause', 'pause', 'attempt']
    await closed(client, task)


@pytest.mark.parametrize('request_', [(RECONNECT, None), (INVALID_SESSION, False)], ids=['RECONNECT', 'INVALID_SESSION'])
@pytest.mark.asyncio
async def test_connection_that_worked_is_replaced_without_a_pause(gateway, request_):
    client, task = await started(gateway, 1)
    connection = await reconnected(gateway, client, gateway.connections[0], task)
    assert connection.login == RESUME
    await connection.send(*request_)
    connection = await gateway.connection(3, login=True)
    await up(gateway, client, 0, task=task)
    assert connection.login == (RESUME if request_[0] == RECONNECT else IDENTIFY)
    assert 'pause' not in gateway.history and 'short pause' not in gateway.history
    await closed(client, task)


@pytest.mark.asyncio
async def test_attempt_that_close_cuts_off_leaves_no_pause_behind(gateway):
    client, task = await started(gateway)
    gate = gateway.gate()
    gateway.delay = 1000.0
    gateway.plans = [held_until(gate)]
    await gateway.connections[0].send(RECONNECT)
    await gate.reached()
    await closed(client, task)
    await settle()
    assert 'pause' not in gateway.history
    gate.open()


# QueueStarvation: shards that keep failing keep another one from getting a turn


@pytest.mark.asyncio
async def test_shards_that_keep_failing_do_not_starve_another(gateway):
    client, task = await started(gateway, 4)
    gate = gateway.gate()

    async def refuse_to_resume(connection):
        await connection.hello()
        await connection.logged_in()
        if connection.login == RESUME:
            await connection.close(4000)
        else:
            await connection.answer_login()

    # The client is busy with shard 0 while the others are lost
    gateway.plans = [held_until(gate)]
    await gateway.connections[0].send(RECONNECT)
    await gate.reached()
    gateway.hosts[DEFAULT] = gateway.hosts[RESUME_HOST] = refuse_to_resume
    for connection, request in zip(
        gateway.connections[1:4], [(INVALID_SESSION, False), (RECONNECT, None), (RECONNECT, None)]
    ):
        await connection.send(*request)
        await until(lambda: not connection.open, 'the shard to leave')
    gate.open()

    await until(lambda: len(gateway.connections) >= 40 or task.done(), 'attempts')
    assert (IDENTIFY, 1) in logins(gateway, 4)[:10]
    gateway.hosts[DEFAULT] = gateway.hosts[RESUME_HOST] = accept
    await up(gateway, client, *range(4), task=task)
    await closed(client, task)


@pytest.mark.asyncio
async def test_lost_shards_are_connected_in_order(gateway):
    client, task = await started(gateway, 7)
    gate = gateway.gate()
    gateway.plans = [held_until(gate)]
    await gateway.connections[0].send(RECONNECT)
    await gate.reached()
    for connection in gateway.connections[1:7]:
        await connection.send(RECONNECT)
        await until(lambda: not connection.open, 'the shard to leave')
    gate.open()

    await gateway.connection(14, login=True)
    await up(gateway, client, *range(7), task=task)
    assert logins(gateway, 7) == [(RESUME, shard) for shard in range(7)]
    await closed(client, task)


# SessionGivenUp: a shard starts a new session though Discord still has the old one


@pytest.mark.asyncio
async def test_outage_costs_no_session(gateway):
    client, task = await started(gateway, 4)
    gateway.hosts[DEFAULT] = gateway.hosts[RESUME_HOST] = None
    for connection in gateway.connections[:4]:
        connection.abort()
    await until(lambda: gateway.history.count('pause') >= 12, 'failed attempts')
    gateway.hosts[DEFAULT] = gateway.hosts[RESUME_HOST] = accept

    await gateway.connection(8, login=True)
    await up(gateway, client, *range(4), task=task)
    assert sorted(logins(gateway, 4)) == [(RESUME, shard) for shard in range(4)]
    await closed(client, task)


@pytest.mark.asyncio
async def test_network_error_costs_no_session(gateway, monkeypatch):
    client, task = await started(gateway)
    fail_sends_of(monkeypatch, client, 0, ConnectionResetError('the network is gone'))
    await gateway.connections[0].send(HEARTBEAT)

    await gateway.connection(3, login=True)
    await up(gateway, client, 0, 1, task=task)
    assert logins(gateway, 2) == [(RESUME, 0)]
    await closed(client, task)


@pytest.mark.asyncio
async def test_connect_on_a_lost_shard_costs_no_session(gateway):
    client, task, gate = await with_a_stale_event(gateway)
    assert logins(gateway, 3) == [(RESUME, 0)]
    gate.open()
    await up(gateway, client, 0, 1, 2, task=task)
    await closed(client, task)


@pytest.mark.parametrize('call', ['reconnect', 'disconnect'])
@pytest.mark.asyncio
async def test_leaving_a_connected_shard_ends_its_session(gateway, call):
    client, task = await started(gateway)
    shard = client.get_shard(0)
    await getattr(shard, call)()
    await until(lambda: gateway.connections[0].close_code == 1000, 'the old connection to close')
    await shard.connect()
    await up(gateway, client, 0, 1, task=task)
    assert logins(gateway, 2) == [(IDENTIFY, 0)]
    await closed(client, task)


# ResumeWithoutSession: a shard sends RESUME without a session ID


@pytest.mark.asyncio
async def test_identify_if_the_connection_is_lost_before_ready(gateway):
    client, task = await started(gateway)
    gateway.plans = [refuse_login(4000)]
    await gateway.connections[0].send(INVALID_SESSION, False)

    await gateway.connection(4, login=True)
    await up(gateway, client, 0, 1, task=task)
    assert [connection.login for connection in gateway.connections[2:]] == [IDENTIFY, IDENTIFY]
    await closed(client, task)


# ReconnectFalseIgnored: start(reconnect=False) repeats the launch of a shard forever


@pytest.mark.parametrize('shard', [0, 1])
@pytest.mark.parametrize(
    'answer, error, attribute, code',
    [(503, aiohttp.WSServerHandshakeError, 'status', 503), (drop(4000), discord.ConnectionClosed, 'code', 4000)],
    ids=['503', 'dropped'],
)
@pytest.mark.asyncio
async def test_failed_launch_ends_start_without_reconnect(gateway, shard, answer, error, attribute, code):
    gateway.plans = [accept] * shard + [answer]
    client = gateway.client(Bot, shard_count=2)
    task = gateway.start(client, reconnect=False)

    with pytest.raises(error) as caught:
        await ended(task, 'start() to raise')
    assert getattr(caught.value, attribute) == code
    assert client.is_closed()
    assert client.closes == 1
    assert gateway.history == [DEFAULT] * (shard + 1)


@pytest.mark.asyncio
async def test_launch_closed_with_1000_ends_start_quietly_without_reconnect(gateway):
    gateway.plans = [accept, drop(1000)]
    client = gateway.client(Bot, shard_count=2)
    task = gateway.start(client, reconnect=False)

    await ended(task, 'start() to return')
    assert client.is_closed()
    assert client.closes == 1


@pytest.mark.parametrize('shard', [0, 1])
@pytest.mark.asyncio
async def test_close_during_the_launch_is_no_error_without_reconnect(gateway, shard):
    gate = gateway.gate()
    gateway.plans = [accept] * shard + [held_until(gate)]
    client = gateway.client(Bot, shard_count=2)
    task = gateway.start(client, reconnect=False)
    await gate.reached()

    await close(client)
    gate.open()
    await ended(task, 'start() to return')
    assert client.closes == 1


@pytest.mark.asyncio
async def test_repeated_launch_is_not_the_first_identify(gateway):
    # The first IDENTIFY of a client doesn't have to wait. A repeated one does
    class Hooked(ShardedClient):
        calls = []

        async def before_identify_hook(self, shard_id, *, initial=False):
            self.calls.append((shard_id, initial))

    gateway.plans = [drop(4000)]
    client = gateway.client(Hooked, shard_count=2)
    task = gateway.start(client)
    await until(lambda: forget_launch_errors(gateway), 'a failed attempt')
    await settle()
    gateway.skip(5)
    await up(gateway, client, 0, 1, task=task)
    assert client.calls == [(0, False), (1, False)]
    await closed(client, task)


# LaunchRecursion: start() raises RecursionError after a long outage


@pytest.mark.asyncio
async def test_launch_survives_a_long_outage(gateway, monkeypatch):
    class Offline(aiohttp.TCPConnector):
        attempts = 0

        async def connect(self, req, *args, **kwargs):
            if req.url.path != DEFAULT:
                return await super().connect(req, *args, **kwargs)
            self.attempts += 1
            raise OSError('no network')

    connector, limit = Offline(limit=0), sys.getrecursionlimit()
    client = gateway.client(Bot, shard_count=1, connector=connector)
    task = gateway.start(client)
    await until(lambda: connector.attempts, 'an attempt')
    monkeypatch.setattr('discord.shard._log.exception', lambda *args: None)
    sys.setrecursionlimit(400)
    try:
        while connector.attempts < 500 and not task.done():
            gateway.skip(5)
            await settle()
    finally:
        sys.setrecursionlimit(limit)
    forget_launch_errors(gateway)
    assert not task.done(), f'start() ended after {connector.attempts} attempts'
    await closed(client, task)


# OrphanConnection: a connection stays open after an error, and nobody reads it


@pytest.mark.asyncio
async def test_connection_is_closed_if_a_reply_fails(gateway, monkeypatch):
    client, task = await started(gateway)
    first = gateway.connections[0]
    fail_sends_of(monkeypatch, client, 0, ConnectionResetError('the network is gone'))
    await first.send(HEARTBEAT)

    await gateway.connection(3, login=True)
    await until(lambda: not first.open, 'the connection to close')
    await up(gateway, client, 0, 1, task=task)
    await closed(client, task)


@pytest.mark.asyncio
async def test_disconnect_event_does_not_wait_for_discord(gateway, monkeypatch):
    client, task = await started(gateway)
    first = gateway.connections[0]
    first.stop_reading()
    fail_sends_of(monkeypatch, client, 0, ConnectionResetError('the network is gone'))
    await first.send(HEARTBEAT)

    # The shard waits for the answer to its close frame after that, and can be cancelled there
    await until(lambda: client.seen, 'on_shard_disconnect')
    assert client.seen == [('disconnect', 0)]
    first.abort()
    await closed(client, task)


# HiddenError: start(reconnect=False) returns as if the client was closed on purpose


@pytest.mark.asyncio
async def test_start_raises_the_error_that_ended_it_without_reconnect(gateway):
    client, task = await started(gateway, reconnect=False)
    gateway.hosts[RESUME_HOST] = None
    await gateway.connections[0].send(RECONNECT)

    with pytest.raises(aiohttp.ServerDisconnectedError):
        await ended(task, 'start() to raise')
    assert client.is_closed()


@pytest.mark.asyncio
async def test_start_returns_if_discord_closes_normally_without_reconnect(gateway):
    client, task = await started(gateway, reconnect=False)
    await gateway.connections[0].close(1000)
    await ended(task, 'start() to return')
    assert client.is_closed()


# ErrorAfterClose: start() raises an error, or calls close() again, though the client is already being closed


@pytest.mark.asyncio
async def test_call_for_a_shard_while_closing_does_not_make_start_raise(gateway):
    gate = gateway.gate()
    client, task = await started(gateway, connector=SlowConnector(gate))
    closing = asyncio.create_task(client.close())
    await gate.reached()

    await client.get_shard(1).connect()
    await settle()
    gate.open()
    await ended(closing, 'close()')
    await ended(task, 'start() to return')
    assert client.closes == 1


@pytest.mark.asyncio
async def test_fatal_code_while_closing_does_not_close_again(gateway):
    client, task = await started(gateway, reconnect=False)
    gate = gateway.gate()
    await clean_up_with(client, gate)
    closing = asyncio.create_task(client.close())
    await gate.reached()

    await gateway.connections[0].close(4014)
    await until(client.get_shard(0).is_closed, 'the shard to be lost')
    await settle()
    gate.open()
    await ended(closing, 'close()')
    await ended(task, 'start() to return')
    assert client.closes == 1


# CloseStopsOnError: closing stops halfway if a cleanup raises


@pytest.mark.asyncio
async def test_closing_goes_on_if_a_cleanup_raises(gateway):
    async def fail():
        raise ValueError('unload failed')

    client, task = await started(gateway)
    await clean_up_with(client, fail)
    with pytest.raises(ValueError, match='unload failed'):
        await close(client)

    await ended(task, 'start() to return')  # the error was for the caller of close()
    await until(lambda: not any(c.open for c in gateway.connections), 'the shards to close')
    assert [c.close_code for c in gateway.connections] == [1000, 1000]
    assert all(session.closed for session in gateway.http_sessions)
    assert not client.is_ready()


@pytest.mark.asyncio
async def test_closing_goes_on_if_it_is_cancelled(gateway, monkeypatch):
    # Every task is cancelled while a shard waits for Discord's close frame, as at the end of asyncio.run()
    client, task = await started(gateway)
    first = await wait_for_close_frame(gateway, monkeypatch, client, 0)
    closing = asyncio.create_task(client.close())
    await until(lambda: not gateway.connections[1].open, 'shard 1 to close')
    await settle()
    assert not closing.done()

    client._closing_task.cancel()
    await until(closing.done, 'close() to end')
    assert closing.cancelled()
    assert all(session.closed for session in gateway.http_sessions)
    assert not client.is_ready()
    await ended(task, 'start() to return')
    first.abort()


# SocketOpenedDuringClose: a connection that opens while the client closes is only cut off


@pytest.mark.parametrize('launch', [False, True], ids=['connect', 'launch'])
@pytest.mark.asyncio
async def test_connection_that_opens_while_closing_is_closed(gateway, monkeypatch, launch):
    client = gateway.client(Bot, shard_count=2)
    gate = gateway.gate()
    if launch:
        client.held[1] = gate
        task = gateway.start(client)
        await gate.reached()
        await up(gateway, client, 0)
    else:
        task, _ = await gateway.connected(client)
        await up(gateway, client, 0, 1)
        await client.get_shard(1).disconnect()
        client.held[1] = gate
        call = asyncio.create_task(client.get_shard(1).connect())
        await gate.reached()

    # Shard 0 waits for Discord's close frame, so the closing is over the list of shards and before the HTTP session
    first = await wait_for_close_frame(gateway, monkeypatch, client, 0)
    last = gateway.connections[-1]
    closing = asyncio.create_task(client.close())
    await settle()
    assert not closing.done()
    gate.open()
    await until(lambda: not last.open, 'the new connection to close')
    assert last.close_code == 1000
    assert not closing.done()

    first.abort()
    await ended(closing, 'close()')
    await ended(task, 'start() to return')
    if not launch:
        await ended(call, 'connect()')


# CancelledDisconnect: a shard stays open if its disconnect() is cancelled at once, and nobody reads it


@pytest.mark.asyncio
async def test_cancelled_disconnect_closes_the_shard(gateway):
    client, task = await started(gateway)
    first = gateway.connections[0]
    call = asyncio.create_task(client.get_shard(0).disconnect())
    await asyncio.sleep(0)  # up to the point where it waits for the reader to leave
    call.cancel()
    await until(call.done, 'disconnect() to end')
    assert call.cancelled()

    await until(lambda: not first.open, 'the connection to close')
    assert first.close_code == 1000
    assert client.get_shard(0).is_closed()
    await until(lambda: client.seen, 'on_shard_disconnect')
    assert client.seen == [('disconnect', 0)]
    await closed(client, task)


# ReturnsWhileClosing: start() returns while the client still closes, so clear() can't follow


async def returns_once_closed(gateway, client, task, go_on):
    """`await client.start(token); client.clear()`, while something else closes the client."""
    gate = gateway.gate()
    await clean_up_with(client, gate)
    closing = asyncio.create_task(client.close())
    await gate.reached()
    go_on.open()
    await settle()
    assert not task.done()

    async def restart():
        await task
        client.clear()  # at once, without another await

    restarting = asyncio.create_task(restart())
    gate.open()
    await ended(restarting, 'start() and clear()')
    await ended(closing, 'close()')


@pytest.mark.asyncio
async def test_start_returns_after_the_closing_while_a_shard_reconnects(gateway):
    client, task = await started(gateway)
    gate = gateway.gate()
    gateway.plans = [held_until(gate, drop(4000))]
    await gateway.connections[0].send(RECONNECT)
    await gate.reached()
    await returns_once_closed(gateway, client, task, gate)


@pytest.mark.asyncio
async def test_start_returns_after_the_closing_while_a_shard_launches(gateway):
    gate = gateway.gate()
    gateway.plans = [held_until(gate, drop(4000))]
    client = gateway.client(Bot, shard_count=2)
    task = gateway.start(client)
    await gate.reached()
    await returns_once_closed(gateway, client, task, gate)


def test_connect_on_a_closed_client_returns_in_another_event_loop(monkeypatch):
    client = Bot(intents=discord.Intents.none(), shard_count=2, guild_ready_timeout=0.01)

    async def use():
        async with FakeGateway.run(monkeypatch) as gateway:
            task, _ = await gateway.connected(client)
            await closed(client, task)

    async def use_again():
        async with FakeGateway.run(monkeypatch) as gateway:
            await ended(asyncio.create_task(client.connect()), 'connect() to return')
            assert gateway.history == []

    asyncio.run(use())
    asyncio.run(use_again())


# OldOpeningSurvives: a start() from before clear() goes on in the reopened client


async def reopened_while_held(gateway, launch, run=None):
    """close(), clear() and start() while an attempt of the first start() is in before_identify_hook.

    The attempt then goes on, or does run(). Returns the client, the old start(), the new one and the gate of the attempt.
    """
    gate, client = gateway.gate(), gateway.client(Bot, shard_count=2)

    async def held(shard_id, *, initial=False):
        await gate()
        if run is not None:
            await run()

    if launch:
        client.before_identify_hook = held
        old = gateway.start(client)
    else:
        old, _ = await gateway.connected(client)
        await up(gateway, client, 0, 1)
        client.before_identify_hook = held
        await gateway.connections[0].send(INVALID_SESSION, False)
    await gate.reached()
    await close(client)
    assert not old.done()

    del client.before_identify_hook
    new = reopen(gateway, client)
    await up(gateway, client, 0, 1, task=new)
    client.seen.clear()
    return client, old, new, gate


@pytest.mark.parametrize('launch', [True, False], ids=['launch', 'reconnect'])
@pytest.mark.asyncio
async def test_start_from_before_clear_ends(gateway, launch):
    client, old, new, gate = await reopened_while_held(gateway, launch)
    count = len(gateway.connections)
    gate.open()
    await ended(old, 'the old start() to end')
    await settle()
    assert len(gateway.connections) == count
    await up(gateway, client, 0, 1, task=new)
    await closed(client, new)


@pytest.mark.asyncio
async def test_attempt_from_before_clear_is_quiet(gateway):
    async def fail():
        raise OSError('no network')

    client, old, new, gate = await reopened_while_held(gateway, False, fail)
    gate.open()
    await ended(old, 'the old start() to end')
    await settle()
    assert client.seen == []
    await closed(client, new)


@pytest.mark.asyncio
async def test_old_start_does_not_wait_for_the_next_closing(gateway):
    client, old, new, gate = await reopened_while_held(gateway, False)
    cleanup = gateway.gate()
    await clean_up_with(client, cleanup)
    closing = asyncio.create_task(client.close())
    await cleanup.reached()
    gate.open()
    await ended(old, 'the old start() to end')
    assert not closing.done()
    cleanup.open()
    await ended(closing, 'close()')
    await ended(new, 'start() to return')


# OldShardSurvives: a shard from before clear() connects in the reopened client


@pytest.mark.asyncio
async def test_clear_forgets_the_shards_of_a_closed_client(gateway):
    client, task = await started(gateway)
    await closed(client, task)
    assert sorted(client.shards) == [0, 1]
    client.clear()
    assert client.shards == {}
    await close(client)


@pytest.mark.parametrize('call', ['connect', 'reconnect'])
@pytest.mark.asyncio
async def test_shard_from_before_clear_stays_closed(gateway, call):
    client, task = await started(gateway)
    old = client.get_shard(0)
    await closed(client, task)
    task = reopen(gateway, client)
    await up(gateway, client, 0, 1, task=task)

    await getattr(old, call)()
    await settle()
    assert old.is_closed()
    assert len(gateway.connections) == 4
    await closed(client, task)


# ClearDuringClose: the closing goes on in a client that was cleared meanwhile. The gateway client's fixes cover it


@pytest.mark.asyncio
async def test_clear_while_closing_keeps_the_shards(gateway):
    client, task = await started(gateway)
    gate = gateway.gate()
    await clean_up_with(client, gate)
    closing = asyncio.create_task(client.close())
    await gate.reached()
    with pytest.raises(discord.ClientException):
        client.clear()
    assert sorted(client.shards) == [0, 1]
    gate.open()
    await ended(closing, 'close()')
    await ended(task, 'start() to return')
    await until(lambda: not any(c.open for c in gateway.connections), 'the shards to close')
    assert [c.close_code for c in gateway.connections] == [1000, 1000]


# PresenceDuringLaunch: change_presence() raises if a shard is launched meanwhile


@pytest.mark.asyncio
async def test_change_presence_during_the_launch(gateway):
    client = gateway.client(Bot, shard_count=2)
    gate = client.held[1] = gateway.gate()
    task = gateway.start(client)
    await gate.reached()
    await up(gateway, client, 0)
    async with client.get_shard(0)._parent.ws._rate_limiter.lock:  # as when the shard is rate limited
        call = asyncio.create_task(client.change_presence())
        await settle()
        gate.open()
        await up(gateway, client, 0, 1, task=task)
    await ended(call, 'change_presence()')
    await closed(client, task)


async def guild_of(gateway, client, shard):
    """Discord sends a guild of this shard, where the bot is online."""
    id = shard + 6 << 22  # with one, two or three shards
    me = {'user': {'id': '1', 'username': 'bot', 'discriminator': '0', 'avatar': None}, 'roles': [], 'flags': 0}
    data = {
        'id': str(id),
        'name': 'guild',
        'member_count': 1,
        'members': [{**me, 'joined_at': '2023-11-14T22:13:20+00:00', 'deaf': False, 'mute': False}],
        'presences': [{'user': {'id': '1'}, 'status': 'online', 'activities': [], 'client_status': {}}],
        'roles': [],
        'emojis': [],
    }
    await live(gateway, shard)[0].session.dispatch('GUILD_CREATE', data)
    await until(lambda: client.get_guild(id) is not None, 'the guild')
    guild = client.get_guild(id)
    assert (guild.shard_id, guild.me.status) == (shard, discord.Status.online)
    return guild


@pytest.mark.asyncio
async def test_change_presence_during_the_launch_leaves_the_guilds_of_a_new_shard(gateway):
    client = gateway.client(Bot, shard_count=2)
    gate = client.held[1] = gateway.gate()
    task = gateway.start(client)
    await gate.reached()
    await up(gateway, client, 0)
    old = await guild_of(gateway, client, 0)
    async with client.get_shard(0)._parent.ws._rate_limiter.lock:  # as when the shard is rate limited
        call = asyncio.create_task(client.change_presence(status=discord.Status.idle))
        await settle()
        gate.open()
        await up(gateway, client, 0, 1, task=task)
        new = await guild_of(gateway, client, 1)
    await ended(call, 'change_presence()')
    assert (old.me.status, new.me.status) == (discord.Status.idle, discord.Status.online)
    await closed(client, task)


@pytest.mark.asyncio
async def test_change_presence_that_fails_at_a_shard_updates_the_guilds_of_those_before(gateway):
    client, task = await started(gateway, 3)
    guilds = [await guild_of(gateway, client, shard) for shard in range(3)]
    await client.get_shard(1).disconnect()
    with pytest.raises(aiohttp.ClientConnectionResetError):
        await client.change_presence(status=discord.Status.idle, activity=discord.Game('chess'))
    assert [guild.me.status for guild in guilds] == [discord.Status.idle, discord.Status.online, discord.Status.online]
    assert [len(guild.me.activities) for guild in guilds] == [1, 0, 0]
    presence = 3
    await until(lambda: live(gateway, 0)[0].data(presence), 'the presence of shard 0')
    assert live(gateway, 2)[0].data(presence) == []
    await closed(client, task)


# What has to stay as it is


@pytest.mark.parametrize('answer', [invalidate, drop(4007), drop(4009)], ids=['INVALID_SESSION', '4007', '4009'])
@pytest.mark.asyncio
async def test_refused_session_is_given_up(gateway, answer):
    client, task = await started(gateway)
    gateway.plans = [answer]
    await gateway.connections[0].send(RECONNECT)
    connection = await gateway.connection(4, login=True)
    await up(gateway, client, 0, 1, task=task)
    assert (connection.path, connection.login) == (DEFAULT, IDENTIFY)
    assert len(gateway.sessions) == 3
    await closed(client, task)


@pytest.mark.parametrize('answer', [None, 404, silent], ids=['refuses', '404', 'silent'])
@pytest.mark.asyncio
async def test_unreachable_resume_url_is_given_up(gateway, answer):
    client, task = await started(gateway, 1)
    gateway.hosts[RESUME_HOST] = answer
    await gateway.connections[0].send(RECONNECT)
    if answer is silent:
        await (await gateway.connection(2)).client_reads()
        gateway.skip(61)
    await until(lambda: logins(gateway, 1), 'a login')
    await up(gateway, client, 0, task=task)
    assert gateway.connections[-1].path == DEFAULT
    await closed(client, task)


@pytest.mark.asyncio
async def test_clear_while_connected_keeps_the_shards(gateway):
    client, task = await started(gateway)
    client.clear()
    assert sorted(client.shards) == [0, 1]
    await reconnected(gateway, client, gateway.connections[0], task)
    await up(gateway, client, 0, 1, task=task)
    await closed(client, task)
    await until(lambda: not any(c.open for c in gateway.connections), 'the shards to close')
    assert [c.close_code for c in gateway.connections[1:]] == [1000, 1000]


@pytest.mark.parametrize('own_loop', [False, True])
@pytest.mark.asyncio
async def test_dispatch_from_another_thread(gateway, own_loop):
    class Listening(Bot):
        async def on_song_end(self):
            self.seen.append((asyncio.get_running_loop(), threading.get_ident()))

    async def in_own_loop():
        client.dispatch('song_end')

    client, task = await started(gateway, cls=Listening)
    target = (lambda: asyncio.run(in_own_loop())) if own_loop else (lambda: client.dispatch('song_end'))
    thread = threading.Thread(target=target)
    thread.start()
    await until(lambda: client.seen, 'on_song_end')
    await until(lambda: not thread.is_alive(), 'the thread')
    assert client.seen == [(asyncio.get_running_loop(), threading.get_ident())]
    await closed(client, task)


@pytest.mark.asyncio
async def test_dispatch_after_close_and_clear(gateway):
    class Listening(Bot):
        async def on_song_end(self, when):
            self.seen.append(when)

    client, task = await started(gateway, cls=Listening)
    await closed(client, task)
    client.seen.clear()
    client.dispatch('song_end', 'closed')
    client.clear()
    client.dispatch('song_end', 'cleared')
    await until(lambda: len(client.seen) == 2, 'on_song_end')
    assert client.seen == ['closed', 'cleared']
    await close(client)


@pytest.mark.asyncio
async def test_connector_of_the_user_is_kept(gateway):
    connectors = [aiohttp.TCPConnector(limit=0) for _ in range(2)]
    client, task = await started(gateway, connector=connectors[0])
    await closed(client, task)
    client.clear()
    with pytest.raises(RuntimeError):
        await client.login('token')
    assert client.http.connector is connectors[0]

    client.http.connector = connectors[1]
    task = gateway.start(client)
    await up(gateway, client, 0, 1, task=task)
    assert client.http.connector is connectors[1]
    await closed(client, task)


# All of it together


@pytest.mark.asyncio
async def test_from_the_first_launch_to_the_last(gateway):
    async def saw(*events):
        """These events, in any order. Each shard goes its own way."""
        await until(lambda: len(client.seen) >= len(events), f'{events}, there was {client.seen}')
        await settle()
        assert sorted(client.seen) == sorted(events)
        client.seen.clear()

    async def everyone_is_back(first):
        await gateway.connection(first + 3, login=True)
        await up(gateway, client, 0, 1, 2, task=task)

    client = gateway.client(Bot, shard_count=3)
    task, _ = await gateway.connected(client)
    await up(gateway, client, 0, 1, 2, task=task)
    assert logins(gateway) == [(IDENTIFY, 0), (IDENTIFY, 1), (IDENTIFY, 2)]
    await saw(('connect', 0), ('connect', 1), ('connect', 2))

    # Discord drops one shard. It resumes, and the others don't notice
    others = [gateway.connections[0], gateway.connections[2]]
    await gateway.connections[1].close(4000)
    connection = await gateway.connection(4, login=True)
    await up(gateway, client, 0, 1, 2, task=task)
    assert (connection.path, connection.login, shard_of(gateway, connection)) == (RESUME_HOST, RESUME, 1)
    assert all(other.open for other in others)
    assert gateway.history == [DEFAULT] * 3 + [RESUME_HOST]
    await saw(('disconnect', 1), ('resumed', 1))

    # An outage. Everyone is lost, and resumes when Discord is back
    gateway.hosts[DEFAULT] = gateway.hosts[RESUME_HOST] = None
    for connection in list(gateway.live):
        connection.abort()
    await until(lambda: gateway.history.count('pause') >= 9, 'failed attempts')
    gateway.hosts[DEFAULT] = gateway.hosts[RESUME_HOST] = accept
    await everyone_is_back(4)
    assert sorted(logins(gateway, 4)) == [(RESUME, 0), (RESUME, 1), (RESUME, 2)]
    assert len(gateway.sessions) == 3
    await until(lambda: [event for event, _ in client.seen].count('resumed') == 3, 'every shard to resume')
    client.seen.clear()  # each failed attempt is a disconnect, too

    # Discord has forgotten a session. That shard starts a new one after a short pause
    gateway.history.clear()
    gateway.sessions[2].alive = False
    connection = live(gateway, 2)[0]
    await connection.send(RECONNECT)
    connection = await gateway.connection(9, login=True)
    await up(gateway, client, 0, 1, 2, task=task)
    assert logins(gateway, 7) == [(RESUME, 2), (IDENTIFY, 2)]
    assert gateway.history == [RESUME_HOST, 'short pause', DEFAULT]
    assert connection.session is gateway.sessions[3]
    await until(lambda: ('connect', 2) in client.seen, 'on_shard_connect')
    client.seen.clear()

    last = list(gateway.live)
    await closed(client, task)
    await until(lambda: not any(c.open for c in gateway.connections), 'the shards to close')
    assert [c.close_code for c in last] == [1000] * 3
    assert client.is_closed()
    assert not client.is_ready()

    # The same client once more. It starts from nothing
    client.clear()
    assert not client.is_closed()
    assert client.shards == {}
    task, _ = await gateway.connected(client)
    await up(gateway, client, 0, 1, 2, task=task)
    assert logins(gateway, 9) == [(IDENTIFY, 0), (IDENTIFY, 1), (IDENTIFY, 2)]
    await saw(('connect', 0), ('connect', 1), ('connect', 2))
    await reconnected(gateway, client, live(gateway, 1)[0], task)
    await saw(('disconnect', 1), ('resumed', 1))
    await closed(client, task)
