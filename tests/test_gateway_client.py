"""How a client connects, resumes, reconnects and closes, against a fake Discord. Grouped by the bug that a test is for."""

import asyncio
import concurrent.futures
import contextlib
import gc
import json
import threading
import time
import types

import aiohttp
import pytest
import pytest_asyncio

import discord
from discord import app_commands
from discord.gateway import KeepAliveHandler

from fake_gateway_server import (
    DEFAULT,
    HEARTBEAT,
    IDENTIFY,
    INVALID_SESSION,
    LIMIT,
    RECONNECT,
    RESUME,
    RESUME_HOST,
    Client,
    FakeGateway,
    ShardedClient,
    accept,
    beating,
    drop,
    ended,
    invalidate,
    message_data,
    refuse_login,
    settle,
    silent,
    silent_after_hello,
    until,
)


@pytest_asyncio.fixture
async def gateway(monkeypatch):
    async with FakeGateway.run(monkeypatch) as gateway:
        yield gateway


class HeldClient(Client):
    """Stays in the hook with this name when it gets there for the first time."""

    def __init__(self, hook, gate, **options):
        super().__init__(**options)
        self.hold = hook
        self.gate = gate

    async def _pause(self, hook):
        if self.hold == hook:
            self.hold = None
            await self.gate()

    async def setup_hook(self):
        await self._pause('setup_hook')

    async def before_identify_hook(self, shard_id, *, initial=False):
        await self._pause('before_identify_hook')


def held_client(gateway, hook, cls=HeldClient):
    """A client that is held in a hook, and the gate that holds it."""
    gate = gateway.gate()
    return gateway.client(lambda **options: cls(hook, gate, **options)), gate


class FlakyConnector(aiohttp.TCPConnector):
    """Raises these errors, one each time the client tries to reach the gateway."""

    def __init__(self):
        super().__init__(limit=0)
        self.failures = []

    async def connect(self, req, *args, **kwargs):
        if self.failures and req.url.path in (DEFAULT, RESUME_HOST):
            raise self.failures.pop(0)
        return await super().connect(req, *args, **kwargs)


class Cleanup(app_commands.Translator):
    def __init__(self, run):
        self.run = run

    async def translate(self, string, locale, context):
        return None

    async def unload(self):
        await self.run()


async def clean_up_with(client, run):
    """Await run() while the client closes, before its connection is closed."""
    await app_commands.CommandTree(client).set_translator(Cleanup(run))


async def clear_at_once(client):
    """clear() in the very first turn of the event loop in which it works. The old connect() may still be waking up."""
    end = time.monotonic() + LIMIT
    while True:
        try:
            return client.clear()
        except discord.ClientException:
            assert time.monotonic() < end, f'clear() still raises after {LIMIT:.0f} s'
            await asyncio.sleep(0)


def reopen(client):
    """clear() a closed client. A new connector lets it log in whether or not clear() takes care of that."""
    client.clear()
    client.http.connector = aiohttp.TCPConnector(limit=0)


async def close(client):
    await ended(asyncio.create_task(client.close()), 'close()')


async def closed(client, task):
    await close(client)
    await ended(task, 'start() to return')


# DeadResumeUrl: the client dials a dead resume URL forever, and never the default gateway


@pytest.mark.parametrize('answer', [None, 404, drop(4000), refuse_login(4000)], ids=['hangs-up', '404', 'drops', 'refuses'])
@pytest.mark.asyncio
async def test_dead_resume_url_falls_back_to_the_default_gateway(gateway, answer):
    client = gateway.client()
    task, first = await gateway.connected(client)

    gateway.hosts[RESUME_HOST] = answer
    await first.send(RECONNECT)

    await until(lambda: len(gateway.history) >= 4)
    assert gateway.history[:4] == [DEFAULT, RESUME_HOST, 'pause', DEFAULT]
    await until(lambda: gateway.live)
    # Still the old session, because only the host is gone
    assert gateway.live[0].data(RESUME)[0]['session_id'] == gateway.sessions[0].id
    await closed(client, task)


@pytest.mark.asyncio
async def test_silent_resume_url_falls_back_to_the_default_gateway(gateway):
    client = gateway.client()
    task, first = await gateway.connected(client)

    gateway.hosts[RESUME_HOST] = silent
    await first.send(RECONNECT)
    await (await gateway.connection(2)).client_reads()
    gateway.skip(61)

    await until(lambda: gateway.live or len(gateway.history) > 4)
    assert gateway.history == [DEFAULT, RESUME_HOST, 'pause', DEFAULT]
    await closed(client, task)


# ResumeUrlForgotten: a session that was resumed at the default gateway never goes back to its resume URL


async def reconnected(connection, gateway):
    """Discord asks the client to reconnect once its login has been answered. Returns the next connection."""
    await until(lambda: connection.session is not None, 'the answer to the login')
    number = len(gateway.connections) + 1
    await connection.send(RECONNECT)
    return await gateway.connection(number, login=True)


@pytest.mark.asyncio
async def test_session_keeps_its_resume_url_after_an_outage(gateway):
    client = gateway.client()
    task, first = await gateway.connected(client)

    gateway.hosts[DEFAULT] = gateway.hosts[RESUME_HOST] = 503
    first.abort()
    await until(lambda: gateway.history.count('pause') >= 3, 'three failed attempts')
    gateway.hosts[DEFAULT] = gateway.hosts[RESUME_HOST] = accept
    connection = await gateway.connection(2, login=True)
    assert (connection.path, connection.login) == (DEFAULT, RESUME)

    for _ in range(3):
        connection = await reconnected(connection, gateway)
        assert (connection.path, connection.login) == (RESUME_HOST, RESUME)
    assert len(gateway.sessions) == 1
    await closed(client, task)


@pytest.mark.asyncio
async def test_session_keeps_its_resume_url_after_a_fallback_was_dropped(gateway):
    client = gateway.client()
    task, first = await gateway.connected(client)
    # The resume URL answers 503, and the new session that the client then asks for doesn't start
    gateway.plans = [503, refuse_login(4000)]
    await first.send(RECONNECT)
    third = await gateway.connection(3, login=True)
    assert third.login == RESUME

    fourth = await reconnected(third, gateway)
    assert (fourth.path, fourth.login) == (RESUME_HOST, RESUME)
    await closed(client, task)


@pytest.mark.asyncio
async def test_dead_resume_url_costs_one_attempt_per_reconnect(gateway):
    client = gateway.client()
    task, connection = await gateway.connected(client)
    gateway.hosts[RESUME_HOST] = None
    gateway.history.clear()
    for _ in range(3):
        connection = await reconnected(connection, gateway)
        assert connection.login == RESUME
    assert gateway.history == [RESUME_HOST, 'pause', DEFAULT] * 3
    await closed(client, task)


# BareFallbackUrl: the fallback after a 5xx doesn't ask for the version, encoding and compression that the client decodes


@pytest.mark.asyncio
async def test_fallback_after_a_5xx_asks_for_the_same_format(gateway):
    client = gateway.client()
    task, first = await gateway.connected(client)

    gateway.hosts[RESUME_HOST] = 503
    await first.send(RECONNECT)

    second = await gateway.connection(2, login=True)
    assert second.path == DEFAULT
    assert first.query.keys() == {'v', 'encoding', 'compress'}
    assert second.query == first.query
    await closed(client, task)


# BackoffIgnoresClose: connect() keeps sleeping after close(), for up to 1024 s


@pytest.mark.parametrize('answer', [None, drop(4000)], ids=['refused', 'dropped'])
@pytest.mark.asyncio
async def test_close_ends_the_pause_between_attempts(gateway, answer):
    gateway.delay = 1000.0
    gateway.hosts[DEFAULT] = answer
    client = gateway.client()
    task = gateway.start(client)
    await until(lambda: 'pause' in gateway.history, 'a pause')
    await settle()

    await closed(client, task)
    assert gateway.history == [DEFAULT, 'pause']


@pytest.mark.asyncio
async def test_cancelled_pause_is_forgotten(gateway):
    gateway.delay = 1000.0
    gateway.hosts[DEFAULT] = None
    client = gateway.client()
    task = gateway.start(client)
    for number in (1, 2, 3):
        await until(lambda: gateway.history.count('pause') == number, 'a pause')
        await settle()
        assert len(client._closing._waiters) == 1
        task.cancel()
        await until(task.done, 'start() or connect() to end')
        assert task.cancelled()
        assert not client._closing._waiters
        # The client is still open, so it can connect again
        task = asyncio.create_task(client.connect())
    await until(lambda: gateway.history.count('pause') == 4, 'a pause')
    await closed(client, task)


@pytest.mark.asyncio
async def test_close_ends_the_pause_after_a_refused_session(gateway):
    gateway.delay = 1000.0
    client = gateway.client()
    task, first = await gateway.connected(client)
    gateway.sessions[0].alive = False
    await first.send(RECONNECT)
    await until(lambda: 'short pause' in gateway.history, 'a pause')
    await settle()

    await closed(client, task)
    assert gateway.history == [DEFAULT, RESUME_HOST, 'short pause']


# CancelledClose: cancelling one caller of close() cancels the closing itself


@pytest.mark.parametrize('cancelled', [0, 1], ids=['the first', 'a later one'])
@pytest.mark.asyncio
async def test_closing_goes_on_when_a_caller_is_cancelled(gateway, cancelled):
    client, gate = gateway.client(), gateway.gate()
    await clean_up_with(client, gate)
    task, connection = await gateway.connected(client)

    callers = [asyncio.create_task(client.close())]
    await gate.reached()
    callers.append(asyncio.create_task(client.close()))
    await settle()
    impatient, patient = callers[cancelled], callers[1 - cancelled]
    impatient.cancel()
    await until(impatient.done, 'the cancelled close() to end')
    assert impatient.cancelled()
    await settle()
    gate.open()

    await ended(patient, 'the other close()')
    await ended(task, 'start() to return')
    await until(lambda: not connection.open, 'the connection to close')
    await close(client)


@pytest.mark.parametrize('cls', [Client, ShardedClient])
@pytest.mark.asyncio
async def test_closing_goes_on_when_async_with_is_cancelled(gateway, cls):
    client, gate = gateway.client(cls, shard_count=1), gateway.gate()
    await clean_up_with(client, gate)
    leave = asyncio.Event()

    async def use():
        async with client:
            await leave.wait()

    using = asyncio.create_task(use())
    await settle()
    task, connection = await gateway.connected(client)
    closing = asyncio.create_task(client.close())
    await gate.reached()
    leave.set()
    await settle()
    using.cancel()
    await until(using.done, 'the cancelled `async with` to end')
    gate.open()

    await ended(closing, 'close()')
    await ended(task, 'start() to return')
    await until(lambda: not connection.open, 'the connection to close')


# NoSocketYet: connect() dies of an AttributeError if the very first connection ends before HELLO


@pytest.mark.asyncio
async def test_first_connection_dropped_before_hello(gateway):
    gateway.plans = [drop(4000)]
    client = gateway.client()
    task, _ = await gateway.connected(client)

    assert gateway.live[0].login == IDENTIFY
    await closed(client, task)


@pytest.mark.asyncio
async def test_close_while_waiting_for_the_first_hello(gateway):
    gateway.hosts[DEFAULT] = silent
    client = gateway.client()
    task = gateway.start(client)
    await (await gateway.connection(1)).client_reads()

    await closed(client, task)
    assert gateway.history == [DEFAULT]


# NoBackoff: the client reconnects with no pause if Discord accepts connections but drops each one


def steps(gateway):
    """What the client did, without the addresses that it dialled."""
    return [step if 'pause' in step else 'attempt' for step in gateway.history]


@pytest.mark.parametrize('answer', [drop(4000), refuse_login(4000), invalidate], ids=['drops', 'refuses', 'invalidates'])
@pytest.mark.asyncio
async def test_pause_after_each_attempt_that_did_not_log_in(gateway, answer, caplog):
    caplog.set_level('INFO', logger='discord.client')
    client = gateway.client()
    task, first = await gateway.connected(client)

    gateway.plans = [answer] * 3
    gateway.history.clear()
    await first.send(RECONNECT)

    await until(lambda: steps(gateway).count('attempt') >= 4, 'four attempts')
    # If Discord refuses the RESUME, a new session can follow soon
    first_pause = 'short pause' if answer is invalidate else 'pause'
    assert steps(gateway) == ['attempt', first_pause, 'attempt', 'pause', 'attempt', 'pause', 'attempt']
    assert sum(message.startswith('Attempting a reconnect in') for message in caplog.messages) == 3
    await until(lambda: gateway.live)
    await closed(client, task)


async def refused_after_an_outage(gateway, answer):
    """The client is back after a long outage, and Discord doesn't resume its session."""
    client = gateway.client()
    task, first = await gateway.connected(client)

    gateway.hosts[DEFAULT] = gateway.hosts[RESUME_HOST] = 503
    first.abort()
    # The outage ends between two attempts, not between the two addresses that one of them tries
    await until(lambda: gateway.history.count('pause') >= 6 and gateway.history[-1] == 'pause', 'failed attempts')
    gateway.sessions[0].alive = False
    gateway.plans = [answer]
    gateway.hosts[DEFAULT] = gateway.hosts[RESUME_HOST] = accept

    await until(lambda: len(gateway.sessions) == 2, 'a new session')
    assert [connection.login for connection in gateway.connections] == [IDENTIFY, RESUME, IDENTIFY]
    assert steps(gateway)[-4:] == ['pause', 'attempt', 'short pause', 'attempt']
    await until(lambda: gateway.live)
    await closed(client, task)


@pytest.mark.asyncio
async def test_refused_session_does_not_add_to_the_pauses_of_an_outage(gateway):
    await refused_after_an_outage(gateway, accept)


@pytest.mark.parametrize('errno', [54, 10054])
@pytest.mark.asyncio
async def test_pause_when_the_network_resets_each_attempt(gateway, errno):
    connector = FlakyConnector()
    client = gateway.client(connector=connector)
    task, first = await gateway.connected(client)

    gateway.history.clear()
    connector.failures = [aiohttp.ClientOSError(errno, 'Connection reset by peer') for _ in range(3)]
    await first.send(RECONNECT)

    second = await gateway.connection(2, login=True)
    assert steps(gateway) == ['pause', 'pause', 'pause', 'attempt']
    assert second.login == RESUME
    await closed(client, task)


# ResumeWithoutSession: the client sends RESUME with a session ID of null


@pytest.mark.asyncio
async def test_identify_if_the_connection_is_lost_before_ready(gateway):
    gateway.plans = [refuse_login(4000), refuse_login(4000)]
    client = gateway.client()
    task, _ = await gateway.connected(client)

    assert [connection.login for connection in gateway.connections] == [IDENTIFY] * 3
    await closed(client, task)


@pytest.mark.asyncio
async def test_identify_if_the_first_attempt_after_invalid_session_fails(gateway):
    client = gateway.client()
    task, first = await gateway.connected(client)

    gateway.plans = [invalidate, None]
    await first.send(RECONNECT)

    await until(lambda: len(gateway.live) == 1 and len(gateway.connections) == 3)
    assert [connection.login for connection in gateway.connections] == [IDENTIFY, RESUME, IDENTIFY]
    await closed(client, task)


# RefusedSessionLoop: the client repeats the RESUME that Discord rejects with 4007 or 4009


@pytest.mark.parametrize('cls', [Client, ShardedClient])
@pytest.mark.parametrize('code', [4007, 4009])
@pytest.mark.asyncio
async def test_new_session_after_discord_rejects_the_old_one(gateway, code, cls):
    client = gateway.client(cls, shard_count=1)
    task, first = await gateway.connected(client)

    gateway.hosts[RESUME_HOST] = refuse_login(code)
    await first.close(4000)

    second, third = await gateway.connection(2, login=True), await gateway.connection(3, login=True)
    assert (second.path, second.login) == (RESUME_HOST, RESUME)
    assert (third.path, third.login) == (DEFAULT, IDENTIFY)
    await until(lambda: len(gateway.sessions) == 2, 'a new session')
    await closed(client, task)


@pytest.mark.parametrize('code', [4007, 4009])
@pytest.mark.asyncio
async def test_rejected_session_is_not_tried_again_later(gateway, code):
    client = gateway.client()
    task, first = await gateway.connected(client)

    gateway.plans = [refuse_login(4000)]
    await first.close(code)

    await gateway.connection(3, login=True)
    assert [connection.login for connection in gateway.connections] == [IDENTIFY] * 3
    await closed(client, task)


@pytest.mark.asyncio
async def test_rejected_session_does_not_add_to_the_pauses_of_an_outage(gateway):
    await refused_after_an_outage(gateway, refuse_login(4009))


@pytest.mark.asyncio
async def test_rejected_session_of_a_shard_leaves_its_resume_url(gateway):
    client = gateway.client(ShardedClient, shard_count=1)
    task, first = await gateway.connected(client)

    gateway.plans = [drop(4000)]
    await first.close(4009)

    await gateway.connection(3, login=True)
    assert gateway.history == [DEFAULT, DEFAULT, 'pause', DEFAULT]
    await until(lambda: len(gateway.sessions) == 2, 'a new session')
    await closed(client, task)


# DispatchAfterClose: connect() dies of an AttributeError if it dispatches an event after close()


@pytest.mark.asyncio
async def test_disconnect_event_after_close(gateway):
    class Listening(HeldClient):
        seen = 0

        async def on_disconnect(self):
            self.seen += 1

    client, gate = held_client(gateway, 'before_identify_hook', Listening)
    task = gateway.start(client)
    await gate.reached()
    await close(client)
    gate.open()

    await ended(task, 'start() to return')
    await until(lambda: client.seen == 1, 'on_disconnect')


# CloseCodeLost: Discord receives 4000 instead of 1000, so the session stays alive and the bot can look online


@pytest.mark.asyncio
async def test_close_ends_the_session_at_discord(gateway):
    client = gateway.client()
    task, connection = await gateway.connected(client)
    await settle()

    await closed(client, task)
    await until(lambda: not connection.open, 'the connection to close')
    assert connection.close_code == 1000
    assert not gateway.sessions[0].alive


# HeartbeatReplyQueued: the client waits for the limit on sending before it answers a heartbeat request, and reads nothing


async def reach_the_limit(client):
    for _ in range(200):
        if client.is_ws_ratelimited():
            return
        await client.change_presence()
    raise AssertionError('200 messages, and the client is not rate limited')


@pytest.mark.asyncio
async def test_heartbeat_request_is_answered_while_ratelimited(gateway):
    client = gateway.client()
    task, connection = await gateway.connected(client)
    await reach_the_limit(client)

    before = connection.heartbeats
    await connection.send(HEARTBEAT)
    await until(lambda: connection.heartbeats > before, 'the heartbeat')
    await closed(client, task)


@pytest.mark.parametrize('ratelimited', [False, True])
@pytest.mark.asyncio
async def test_answer_to_a_heartbeat_request_is_a_debug_event(gateway, ratelimited):
    class Listening(Client):
        sent = []

        async def on_socket_raw_send(self, payload):
            self.sent.append(json.loads(payload))

    client = gateway.client(Listening, enable_debug_events=True)
    task, connection = await gateway.connected(client)
    if ratelimited:
        await reach_the_limit(client)
    await settle()
    client.sent.clear()

    before = connection.heartbeats
    await connection.send(HEARTBEAT)
    await until(lambda: connection.heartbeats > before, 'the heartbeat')
    await settle()
    assert client.sent == [connection.received[-1]]
    await closed(client, task)


# OrphanConnection: a connection that the client gave up stays open, and its thread keeps sending heartbeats


@pytest.mark.asyncio
async def test_attempt_that_times_out_is_closed(gateway):
    gateway.delay = 1000.0
    client, gate = held_client(gateway, 'before_identify_hook')
    gateway.start(client)
    await gate.reached()
    connection = await gateway.connection(1)
    assert len(gateway.threads) == 1

    gateway.skip(61)  # connect() gives an attempt 60 s

    await until(lambda: 'pause' in gateway.history, 'the attempt to time out')
    await until(lambda: not connection.open, 'the connection to close')
    await until(lambda: not gateway.threads, 'the heartbeat thread to end')


@pytest.mark.asyncio
async def test_attempt_that_is_cancelled_is_closed(gateway):
    client, gate = held_client(gateway, 'before_identify_hook')
    task = gateway.start(client)
    await gate.reached()
    connection = await gateway.connection(1)

    task.cancel()
    await until(task.done, 'start() to end')
    assert task.cancelled()
    await until(lambda: not connection.open, 'the connection to close')
    await until(lambda: not gateway.threads, 'the heartbeat thread to end')


@pytest.mark.asyncio
async def test_cancelled_attempt_does_not_wait_for_discord(gateway):
    client, gate = held_client(gateway, 'before_identify_hook')
    task = gateway.start(client)
    await gate.reached()
    connection = await gateway.connection(1)
    connection.stop_reading()

    task.cancel()
    await until(task.done, 'start() to end')
    assert task.cancelled()
    connection.abort()


@pytest.mark.asyncio
async def test_attempt_is_closed_if_its_hook_closes_the_client(gateway):
    class Closing(Client):
        async def before_identify_hook(self, shard_id, *, initial=False):
            await self.close()

    client = gateway.client(Closing)
    await ended(gateway.start(client), 'start() to return')
    assert client.is_closed()
    await until(lambda: not gateway.threads, 'the heartbeat thread to end')


def fail_next_send(monkeypatch, error):
    """Raise this error when a client sends its next message."""
    send = aiohttp.ClientWebSocketResponse.send_str
    failures = [error]

    async def fail_once(self, *args, **kwargs):
        if failures:
            raise failures.pop()
        return await send(self, *args, **kwargs)

    monkeypatch.setattr(aiohttp.ClientWebSocketResponse, 'send_str', fail_once)


@pytest.mark.asyncio
async def test_disconnect_event_does_not_wait_for_discord(gateway, monkeypatch):
    class Listening(Client):
        disconnects = 0

        async def on_disconnect(self):
            self.disconnects += 1

    client = gateway.client(Listening)
    task, connection = await gateway.connected(client)
    connection.stop_reading()
    fail_next_send(monkeypatch, ConnectionResetError('the network is gone'))
    await connection.send(HEARTBEAT)

    await until(lambda: client.disconnects == 1, 'on_disconnect')
    # The client waits for the answer to its close frame now, and can be cancelled there
    assert not task.done()
    task.cancel()
    await until(task.done, 'start() to end')
    await settle()
    assert client.disconnects == 1
    connection.abort()


@pytest.mark.parametrize('errno', [32, 10054])
@pytest.mark.asyncio
async def test_connection_is_closed_if_a_reply_fails(gateway, monkeypatch, errno):
    client = gateway.client()
    task, first = await gateway.connected(client)
    fail_next_send(monkeypatch, ConnectionResetError(errno, 'the network is gone'))
    await first.send(HEARTBEAT)

    second = await gateway.connection(2, login=True)
    await until(lambda: not first.open, 'the first connection to close')
    await until(lambda: len(gateway.threads) == 1, 'the first heartbeat thread to end')
    # The connection had worked, so the session goes on at the resume URL. After a reset that happens at once
    assert (second.path, second.login) == (RESUME_HOST, RESUME)
    assert gateway.history.count('pause') == (0 if errno == 10054 else 1)
    await closed(client, task)


# CloseStepRaises: closing stops halfway if a cleanup raises


@pytest.mark.asyncio
async def test_closing_goes_on_if_a_cleanup_raises(gateway):
    async def fail():
        raise ValueError('unload failed')

    client = gateway.client()
    await clean_up_with(client, fail)
    task, connection = await gateway.connected(client)

    with pytest.raises(ValueError, match='unload failed'):
        await close(client)

    await ended(task, 'start() to return')  # the error was for the caller of close()
    await until(lambda: not connection.open, 'the connection to close')
    assert connection.close_code == 1000
    assert all(session.closed for session in gateway.http_sessions)
    assert not client.is_ready()


@pytest.mark.asyncio
async def test_closing_goes_on_if_it_is_cancelled(gateway, monkeypatch):
    # The network stalls while the client answers Discord. Then every task is cancelled, as at the end of asyncio.run()
    client, gate = gateway.client(), gateway.gate()
    task, connection = await gateway.connected(client)
    send = aiohttp.ClientWebSocketResponse.send_str

    async def stall(self, *args, **kwargs):
        await gate()
        return await send(self, *args, **kwargs)

    monkeypatch.setattr(aiohttp.ClientWebSocketResponse, 'send_str', stall)
    await connection.send(HEARTBEAT)
    await gate.reached()
    connection.stop_reading()
    closing = asyncio.create_task(client.close())
    await settle()
    assert not closing.done()  # it waits for Discord's close frame

    client._closing_task.cancel()
    await until(closing.done, 'close() to end')
    assert closing.cancelled()
    assert all(session.closed for session in gateway.http_sessions)
    assert not client.is_ready()
    gate.open()
    await ended(task, 'start() to return')
    connection.abort()


@pytest.mark.asyncio
async def test_start_up_ends_if_a_cleanup_raises(gateway):
    async def fail():
        raise ValueError('unload failed')

    client = gateway.client(guild_ready_timeout=1000.0)
    await clean_up_with(client, fail)
    task = gateway.start(client)
    await until(lambda: client._connection._ready_task, 'READY')
    ready = client._connection._ready_task

    with pytest.raises(ValueError, match='unload failed'):
        await close(client)

    await until(ready.done, 'the ready task to end')
    assert not client.is_ready()
    await ended(task, 'start() to return')


# IdentifyAtResumeUrl: a new session starts at the resume URL of the old one


@pytest.mark.asyncio
async def test_new_session_starts_at_the_default_gateway(gateway):
    client = gateway.client()
    task, first = await gateway.connected(client)

    gateway.plans = [invalidate]
    await first.send(RECONNECT)

    second, third = await gateway.connection(2, login=True), await gateway.connection(3, login=True)
    assert (second.path, second.login) == (RESUME_HOST, RESUME)
    assert (third.path, third.login) == (DEFAULT, IDENTIFY)
    await closed(client, task)


# ThreadOutlivesLoop: the heartbeat thread waits forever for an event loop that is closed


@pytest.mark.filterwarnings('ignore:coroutine .* was never awaited:RuntimeWarning')
@pytest.mark.parametrize('heartbeat_timeout', [60.0, -1.0], ids=['sending', 'closing'])
def test_heartbeat_thread_ends_with_the_loop(monkeypatch, heartbeat_timeout):
    """The loop is closed after the thread scheduled a heartbeat, or the closing of a silent connection."""
    give_up = threading.Event()
    result = concurrent.futures.Future.result

    def short_result(self, timeout=None):
        # The thread waits 10 s at a time
        while True:
            if give_up.is_set():
                raise RuntimeError('the test is over')
            try:
                return result(self, 0.01)
            except concurrent.futures.TimeoutError:
                if timeout is not None:
                    raise

    monkeypatch.setattr(concurrent.futures.Future, 'result', short_result)
    scheduled = threading.Event()

    class Loop(asyncio.SelectorEventLoop):
        def call_soon_threadsafe(self, *args, **kwargs):
            handle = super().call_soon_threadsafe(*args, **kwargs)
            scheduled.set()
            return handle

    async def nothing(*args):
        pass

    loop = Loop()
    ws = types.SimpleNamespace(
        HEARTBEAT=1,
        sequence=None,
        thread_id=threading.get_ident(),
        loop=loop,
        send_heartbeat=nothing,
        close=nothing,
        _max_heartbeat_timeout=heartbeat_timeout,
    )
    thread = KeepAliveHandler(ws=ws, interval=0.001, shard_id=None)
    thread.start()
    try:
        assert scheduled.wait(10)
        loop.close()
        thread.join(5)
        assert not thread.is_alive()
    finally:
        loop.close()
        give_up.set()
        thread.stop()
        thread.join(10)


# ReopenClosedConnector: start() after close() and clear() raises "Session is closed"


@pytest.mark.parametrize('cls', [Client, ShardedClient])
@pytest.mark.asyncio
async def test_start_after_close_and_clear(gateway, cls):
    client = gateway.client(cls, shard_count=1)
    for number in (1, 2, 3):
        task, _ = await gateway.connected(client)
        await closed(client, task)
        client.clear()
        assert not client.is_closed()
        assert not client.is_ready()
        assert len(gateway.sessions) == number


@pytest.mark.asyncio
async def test_reopening_with_the_users_own_closed_connector_says_so(gateway):
    client = gateway.client(connector=aiohttp.TCPConnector())
    task, _ = await gateway.connected(client)
    await closed(client, task)
    client.clear()

    with pytest.raises(RuntimeError, match='connector'):
        await ended(gateway.start(client))


# ReopenWithoutLoop: the heartbeat thread of a client that was reopened without `async with` dies at once


@pytest.mark.asyncio
async def test_reopened_client_sends_heartbeats(gateway):
    client = gateway.client()
    task, _ = await gateway.connected(client)
    await closed(client, task)
    reopen(client)

    gateway.hosts[DEFAULT] = beating(0.02)
    task, second = await gateway.connected(client)
    await until(lambda: second.heartbeats >= 3, 'heartbeats')
    await closed(client, task)


@pytest.mark.asyncio
async def test_sharded_client_restarts_after_a_cancelled_start(gateway):
    # Closing leaves a message for connect() in the shard queue, which a cancelled connect() never takes
    client = gateway.client(ShardedClient, shard_count=1)
    for _ in range(2):
        task, _ = await gateway.connected(client)
        task.cancel()
        await until(task.done, 'start() to end')
        await close(client)
        reopen(client)

    task, connection = await gateway.connected(client)
    await settle()
    assert not task.done()
    assert connection.open
    await closed(client, task)


@pytest.mark.asyncio
async def test_wait_until_ready_from_before_close(gateway):
    client = gateway.client()
    gateway.plans = [silent_after_hello]
    async with client:
        task = gateway.start(client)
        waiting = asyncio.create_task(client.wait_until_ready())
        await gateway.connection(1, login=True)
        await closed(client, task)
    reopen(client)
    async with client:
        task, _ = await gateway.connected(client)
        try:
            await ended(waiting, 'wait_until_ready()')
        finally:
            waiting.cancel()
        await closed(client, task)


# ReopenResumesOldSession: the reopened client resumes the session from before, so it never becomes ready


@pytest.mark.asyncio
async def test_reopened_client_starts_a_new_session(gateway):
    client = gateway.client()
    async with client:
        task, _ = await gateway.connected(client)
        await closed(client, task)
    reopen(client)
    gateway.sessions[0].alive = True  # Discord hasn't noticed the end of the old session yet

    gateway.plans = [None]
    async with client:
        task = gateway.start(client)
        second = await gateway.connection(2, login=True)
        assert second.login == IDENTIFY
        await gateway.ready(client, task)
        await closed(client, task)


# OldLoopSurvivesClear: two connect() loops run for one client


@contextlib.asynccontextmanager
async def reopened_while_held(gateway, hook, *, cls=HeldClient, reconnect=True):
    """close(), clear() and start() while the first start() is in a hook. Then let the hook go on.

    Gives the client, the old start() and the new one.
    """
    client, gate = held_client(gateway, hook, cls)
    async with client:
        old = gateway.start(client, reconnect=reconnect)
        await gate.reached()
        await close(client)
    reopen(client)
    async with client:
        new = gateway.start(client, reconnect=reconnect)
        await gateway.ready(client, new)
        gate.open()
        yield client, old, new
        await closed(client, new)


@pytest.mark.parametrize('answer', [None, silent], ids=['in a pause', 'waiting for HELLO'])
@pytest.mark.asyncio
async def test_clear_before_the_old_connect_notices(gateway, answer):
    gateway.delay = 1000.0
    gateway.plans = [answer]
    connector = aiohttp.TCPConnector(limit=0)
    client = gateway.client(connector=connector)
    old = gateway.start(client)
    if answer is None:
        await until(lambda: 'pause' in gateway.history, 'a pause')
        await connector.close()  # so that there is nothing left to wait for in close()
    else:
        # Before Python 3.12, wait_for() runs the attempt in a task of its own, so connect() hears of its end later
        await (await gateway.connection(1)).client_reads()
    await settle()
    closing = asyncio.create_task(client.close())
    await asyncio.sleep(0)
    await clear_at_once(client)
    assert not old.done()
    client.http.connector = aiohttp.TCPConnector(limit=0)

    new, _ = await gateway.connected(client)
    await ended(closing, 'close()')
    await ended(old, 'the old start() to end')
    assert [step for step in gateway.history if step != 'pause'] == [DEFAULT, DEFAULT]
    assert len(gateway.live) == 1
    await closed(client, new)


@pytest.mark.asyncio
async def test_old_connect_does_not_wait_for_the_next_closing(gateway):
    gateway.delay = 1000.0
    gateway.hosts[DEFAULT] = None
    connector = aiohttp.TCPConnector(limit=0)
    client, gate, cleanups = gateway.client(connector=connector), gateway.gate(), []

    async def hold_the_second_time():
        cleanups.append(1)
        if len(cleanups) == 2:
            await gate()

    await clean_up_with(client, hold_the_second_time)
    old = gateway.start(client)
    await until(lambda: 'pause' in gateway.history, 'a pause')
    await connector.close()  # so that there is nothing left to wait for in close()
    await settle()
    first = asyncio.create_task(client.close())
    await asyncio.sleep(0)

    async def clear_and_close():
        await clear_at_once(client)
        assert not old.done()
        await client.close()

    second = asyncio.create_task(clear_and_close())
    await gate.reached()
    await ended(old, 'the old start() to end')
    assert not second.done()
    gate.open()
    await ended(first, 'the first close()')
    await ended(second, 'the second close()')


class TwoSteps(HeldClient):
    async def start(self, token, *, reconnect=True):
        await self.login(token)
        await self.connect(reconnect=reconnect)


@pytest.mark.parametrize('cls', [HeldClient, TwoSteps])
@pytest.mark.asyncio
async def test_login_from_before_clear_ends(gateway, cls):
    async with reopened_while_held(gateway, 'setup_hook', cls=cls) as (_, old, _):
        with pytest.raises(discord.ClientException, match='closed and cleared'):
            await ended(old, 'the old start() to end')
        assert gateway.history == [DEFAULT]
        assert len(gateway.live) == 1


@pytest.mark.asyncio
async def test_connect_from_before_clear_ends(gateway):
    async with reopened_while_held(gateway, 'before_identify_hook') as (_, old, _):
        await ended(old, 'the old start() to end')
        assert gateway.history == [DEFAULT, DEFAULT]
        assert len(gateway.live) == 1


# OldLoopDisturbsNew: the old connect() dispatches `disconnect` to the reopened client, or closes it


class CountsDisconnects(HeldClient):
    disconnects = 0

    async def on_disconnect(self):
        self.disconnects += 1


@pytest.mark.parametrize('reconnect', [True, False])
@pytest.mark.asyncio
async def test_connect_from_before_clear_is_quiet(gateway, reconnect):
    options = {'cls': CountsDisconnects, 'reconnect': reconnect}
    async with reopened_while_held(gateway, 'before_identify_hook', **options) as (client, old, new):
        await ended(old, 'the old start() to end')
        await settle()
        assert client.disconnects == 0
        assert not client.is_closed()
        assert not new.done()
        assert len(gateway.live) == 1


@pytest.mark.asyncio
async def test_request_to_reconnect_from_before_clear_is_quiet(gateway, caplog):
    caplog.set_level('DEBUG', logger='discord.gateway')

    class Recorder(Client):
        def __init__(self, **options):
            super().__init__(**options)
            self.events = []

        def dispatch(self, event, /, *args, **kwargs):
            self.events.append(event)
            super().dispatch(event, *args, **kwargs)

    gateway.plans = [silent]
    client = gateway.client(Recorder)
    old = gateway.start(client)
    connection = await gateway.connection(1)
    await connection.client_reads()
    # The client answers RECONNECT with a close frame and waits for ours. Its close() ends that wait.
    connection.stop_reading()
    await connection.send(RECONNECT)
    await until(lambda: 'Received RECONNECT opcode.' in caplog.messages, 'the client to read it')
    closing = asyncio.create_task(client.close())
    await asyncio.sleep(0)
    await clear_at_once(client)
    # Before Python 3.12, connect() hears of the request only now
    client.events.clear()

    await ended(closing, 'close()')
    await ended(old, 'the old start() to end')
    assert client.events == []
    connection.abort()


# ClearDuringClose: clear() while the client is closing lets the old closing end the reopened client


@pytest.mark.asyncio
async def test_clear_raises_while_closing(gateway):
    client, gate = gateway.client(), gateway.gate()
    await clean_up_with(client, gate)
    task, _ = await gateway.connected(client)
    impatient = asyncio.create_task(client.close())
    await gate.reached()

    with pytest.raises(discord.ClientException, match='closing'):
        client.clear()
    assert client.is_closed()
    assert client.is_ready()
    assert client.user is not None

    gate.open()
    await ended(impatient, 'close()')
    await ended(task, 'start() to return')
    client.clear()
    assert not client.is_closed()


# ReturnsWhileClosing: start() returns while the client is still closing, so a clear() after it breaks the client


@pytest.mark.asyncio
async def test_restart_loop(gateway):
    class Listening(Client):
        ready = 0

        async def on_ready(self):
            self.ready += 1
            self.closing = asyncio.create_task(self.close())

    client = gateway.client(Listening)

    async def restart():
        for _ in range(3):
            client.http.connector = aiohttp.TCPConnector(limit=0)
            await client.start('token')
            client.clear()  # at once, without another await

    await ended(asyncio.create_task(restart()), 'three rounds')
    assert client.ready == 3
    assert len(gateway.sessions) == 3


@pytest.mark.asyncio
async def test_start_returns_after_the_closing(gateway):
    class Listening(Client):
        disconnects = 0

        async def on_disconnect(self):
            self.disconnects += 1

    client, gate, order = gateway.client(Listening), gateway.gate(), []

    async def cleanup():
        await gate()
        order.append('cleaned up')

    await clean_up_with(client, cleanup)
    task, connection = await gateway.connected(client)
    task.add_done_callback(lambda _: order.append('returned'))
    closing = asyncio.create_task(client.close())
    await gate.reached()
    await connection.close(4000)
    await until(lambda: client.disconnects == 1, 'on_disconnect')
    await settle()
    gate.open()

    await ended(closing, 'close()')
    await ended(task, 'start() to return')
    await settle()
    assert order == ['cleaned up', 'returned']


# CloseCodeOverwritten: the close code is lost if the connection is already going down when the client reads it


@pytest.fixture
def end_of_stream_with_close(monkeypatch):
    """The end of the stream arrives together with the close frame, as it can with TLS."""
    receive = aiohttp.ClientWebSocketResponse.receive

    async def receive_and_end(self, *args, **kwargs):
        message = await receive(self, *args, **kwargs)
        if message.type is aiohttp.WSMsgType.CLOSE:
            self._response.connection.transport.close()
        return message

    monkeypatch.setattr(aiohttp.ClientWebSocketResponse, 'receive', receive_and_end)


@pytest.mark.asyncio
async def test_fatal_code_on_a_dying_connection_ends_start(gateway, end_of_stream_with_close):
    client = gateway.client()
    task, connection = await gateway.connected(client)
    await connection.close(4004)

    with pytest.raises(discord.ConnectionClosed) as caught:
        await ended(task, 'start() to raise')
    assert caught.value.code == 4004
    assert client.is_closed()
    assert gateway.history == [DEFAULT]


@pytest.mark.asyncio
async def test_expired_session_on_a_dying_connection_is_not_resumed(gateway, end_of_stream_with_close):
    client = gateway.client()
    task, connection = await gateway.connected(client)
    await connection.close(4009)

    second = await gateway.connection(2, login=True)
    assert (second.path, second.login) == (DEFAULT, IDENTIFY)
    await closed(client, task)


# ReconnectFalseIgnored: connect(reconnect=False) reconnects after a lost connection


@pytest.mark.parametrize('cls', [Client, ShardedClient])
@pytest.mark.parametrize('how', [4000, 4007, 4009, 'network', 'silence'])
@pytest.mark.asyncio
async def test_lost_connection_ends_start_without_reconnect(gateway, how, cls):
    client = gateway.client(cls, shard_count=1)
    task, connection = await gateway.connected(client, reconnect=False)
    await settle()
    if isinstance(how, int):
        await connection.close(how)
    elif how == 'network':
        connection.abort()
    else:
        gateway.skip(61)

    with pytest.raises(discord.ConnectionClosed) as caught:
        await ended(task, 'start() to raise')
    if isinstance(how, int):
        assert caught.value.code == how
    assert client.is_closed()
    assert gateway.history == [DEFAULT]


@pytest.mark.parametrize('cls', [Client, ShardedClient])
@pytest.mark.asyncio
async def test_connection_lost_before_the_login_ends_start_without_reconnect(gateway, cls):
    # Discord asks for a reconnect, which is followed. The next connection is lost
    client = gateway.client(cls, shard_count=1)
    task, first = await gateway.connected(client, reconnect=False)
    gateway.hosts[RESUME_HOST] = drop(4000)
    await first.send(RECONNECT)

    with pytest.raises(discord.ConnectionClosed):
        await ended(task, 'start() to raise')
    assert client.is_closed()
    assert gateway.history == [DEFAULT, RESUME_HOST]


@pytest.mark.parametrize('cls', [Client, ShardedClient])
@pytest.mark.asyncio
async def test_start_without_reconnect_returns_after_code_1000(gateway, cls):
    client = gateway.client(cls, shard_count=1)
    task, connection = await gateway.connected(client, reconnect=False)
    await connection.close(1000)

    await ended(task, 'start() to return')
    assert client.is_closed()
    assert gateway.history == [DEFAULT]


# CloseCalledTwice: connect() calls the bot's own close() again after the bot closed itself


@pytest.mark.asyncio
async def test_overridden_close_runs_once(gateway):
    class Counting(Client):
        calls = 0

        async def on_ready(self):
            await self.close()

        async def close(self):
            self.calls += 1
            await super().close()

    client = gateway.client(Counting)
    async with client:  # as in Client.run
        await ended(gateway.start(client, reconnect=False), 'start() to return')
    assert client.calls == 1


# PrivilegedLeavesOpen: PrivilegedIntentsRequired is raised with the client and its HTTP session still open


@pytest.mark.asyncio
async def test_privileged_intents_required_closes_the_client(gateway):
    gateway.hosts[DEFAULT] = refuse_login(4014)
    client = gateway.client()

    with pytest.raises(discord.PrivilegedIntentsRequired):
        await ended(gateway.start(client), 'start() to raise')
    assert client.is_closed()
    assert [session.closed for session in gateway.http_sessions] == [True]


# CloseWaitsForItself: a cleanup that calls close() makes the closing wait for itself. Without the fix for
# CancelledClose this is a RuntimeError, which is one way to get CloseStepRaises


@pytest.mark.asyncio
async def test_cleanup_calls_close(gateway):
    client = gateway.client()
    await clean_up_with(client, lambda: client.close())
    task, connection = await gateway.connected(client)

    await ended(asyncio.create_task(client.close()), 'close()')
    await ended(task, 'start() to return')
    await until(lambda: not connection.open, 'the connection to close')


# What works and has to stay that way


@pytest.mark.asyncio
async def test_connection_that_worked_is_resumed_without_a_pause(gateway):
    client = gateway.client()
    task, connection = await gateway.connected(client)

    # The first one worked because of READY, the second one because of RESUMED
    for number in (2, 3):
        await connection.close(4000)
        connection = await gateway.connection(number, login=True)
        await until(lambda: gateway.sessions[0].connection is not None, 'RESUMED')
        await settle()
        assert connection.data(RESUME)[0]['session_id'] == gateway.sessions[0].id
    assert gateway.history == [DEFAULT, RESUME_HOST, RESUME_HOST]
    await closed(client, task)


@pytest.mark.parametrize('code', [4004, 4010, 4011, 4012, 4013])
@pytest.mark.asyncio
async def test_fatal_close_code_ends_start(gateway, code):
    gateway.hosts[DEFAULT] = refuse_login(code)
    client = gateway.client()

    with pytest.raises(discord.ConnectionClosed) as caught:
        await ended(gateway.start(client), 'start() to raise')
    assert caught.value.code == code
    assert client.is_closed()
    assert gateway.history == [DEFAULT]


@pytest.mark.asyncio
async def test_session_is_resumed_after_a_fallback_was_dropped(gateway):
    # The client always tries the session that it has first, and Discord invalidates it if it is gone
    client = gateway.client()
    task, first = await gateway.connected(client)
    gateway.hosts[RESUME_HOST] = 503
    gateway.plans = [503, refuse_login(4000)]
    await first.send(RECONNECT)

    second, third = await gateway.connection(2, login=True), await gateway.connection(3, login=True)
    assert second.login == IDENTIFY
    assert third.data(RESUME)[0]['session_id'] == gateway.sessions[0].id
    await closed(client, task)


@pytest.mark.parametrize('request_', [RECONNECT, INVALID_SESSION], ids=['RECONNECT', 'INVALID_SESSION'])
@pytest.mark.asyncio
async def test_discord_can_ask_for_a_reconnect_without_reconnect(gateway, request_):
    client = gateway.client()
    task, first = await gateway.connected(client, reconnect=False)
    await first.send(request_, False)

    second = await gateway.connection(2, login=True)
    assert second.login == (RESUME if request_ == RECONNECT else IDENTIFY)
    await closed(client, task)


@pytest.mark.asyncio
async def test_disconnect_event_when_closed_while_reading(gateway):
    class Listening(Client):
        async def on_disconnect(self):
            pass

    client = gateway.client(Listening)
    task, _ = await gateway.connected(client)
    await settle()
    await closed(client, task)


@pytest.mark.parametrize('own_loop', [False, True])
@pytest.mark.asyncio
async def test_dispatch_from_another_thread(gateway, own_loop):
    """For example the `after` callback of VoiceClient.play, or a web server that runs next to the bot."""
    where = []

    class Listening(Client):
        async def on_song_end(self):
            where.append((threading.current_thread(), asyncio.get_running_loop()))

    client = gateway.client(Listening)
    task, _ = await gateway.connected(client)

    async def dispatch():
        client.dispatch('song_end')

    target = (lambda: asyncio.run(dispatch())) if own_loop else (lambda: client.dispatch('song_end'))
    thread = threading.Thread(target=target)
    thread.start()
    await until(lambda: where, 'on_song_end')
    await until(lambda: not thread.is_alive(), 'the thread')
    assert where == [(threading.current_thread(), asyncio.get_running_loop())]
    await closed(client, task)


@pytest.mark.asyncio
async def test_connector_of_the_user_is_kept(gateway):
    first, second = aiohttp.TCPConnector(limit=7), aiohttp.TCPConnector(limit=8)
    client = gateway.client(connector=first)
    task, _ = await gateway.connected(client)
    assert client.http.connector is first
    await closed(client, task)
    client.clear()

    client.http.connector = second
    task, _ = await gateway.connected(client)
    assert client.http.connector is second
    await closed(client, task)


@pytest.mark.asyncio
async def test_clear_while_connected_keeps_the_connection(gateway):
    client = gateway.client()
    task, first = await gateway.connected(client)

    client.clear()
    assert client.user is None
    await settle()
    assert first.open
    await first.send(RECONNECT)

    second = await gateway.connection(2, login=True)
    assert second.data(RESUME)[0]['session_id'] == gateway.sessions[0].id
    await closed(client, task)


@pytest.mark.asyncio
async def test_sharded_client_between_clear_and_start(gateway):
    class Listening(ShardedClient):
        songs = 0

        async def on_song_end(self):
            self.songs += 1

    client = gateway.client(Listening, shard_count=1)
    task, _ = await gateway.connected(client)
    await closed(client, task)
    client.clear()

    client.dispatch('song_end')
    await until(lambda: client.songs == 1, 'on_song_end')
    await close(client)
    await close(client)


@pytest.mark.parametrize('enter', [False, True])
@pytest.mark.asyncio
async def test_sharded_restart_loop(gateway, enter):
    gateway.hosts[DEFAULT] = beating(0.02)
    client = gateway.client(ShardedClient, shard_count=1)
    async with client if enter else contextlib.nullcontext():
        for number in (1, 2, 3):
            task, connection = await gateway.connected(client)
            await until(lambda: connection.heartbeats >= 3, 'heartbeats')
            await closed(client, task)
            await until(lambda: not connection.open, 'the connection to close')
            assert connection.close_code == 1000
            assert len(gateway.connections) == number
            reopen(client)


@pytest.mark.asyncio
async def test_sharded_close_before_clear(gateway):
    # A sharded start() doesn't always wait for the closing. close() does, also if start() has returned
    client, gate = gateway.client(ShardedClient, shard_count=1), gateway.gate()
    await clean_up_with(client, gate)
    task, connection = await gateway.connected(client)
    closing = asyncio.create_task(client.close())
    await gate.reached()
    await connection.send(RECONNECT)
    await until(lambda: not connection.open, 'the shard to leave')
    await settle()
    with pytest.raises(discord.ClientException):
        client.clear()

    async def close_and_reopen():
        await client.close()
        reopen(client)  # at once, without another await

    gate.open()
    await ended(asyncio.create_task(close_and_reopen()), 'close() and clear()')
    await ended(closing, 'the first close()')
    await ended(task, 'start() to return')
    task, _ = await gateway.connected(client)
    await closed(client, task)


@pytest.mark.parametrize(
    ('hook', 'wait'),
    # before_identify_hook that waits for close() is under OrphanConnection
    [
        ('before_identify_hook', False),
        *((hook, wait) for hook in ('setup_hook', 'on_connect', 'on_ready') for wait in (True, False)),
    ],
)
@pytest.mark.asyncio
async def test_close_from_a_hook(gateway, hook, wait):
    async def run(self, *args, **kwargs):
        if wait:
            await self.close()
        else:
            self.closing = asyncio.create_task(self.close())

    client = gateway.client(type('Closing', (Client,), {hook: run}))
    await ended(gateway.start(client), 'start() to return')
    assert client.is_closed()


@pytest.mark.asyncio
async def test_start_can_be_cancelled_while_closing(gateway):
    gateway.delay = 1000.0
    gateway.hosts[DEFAULT] = None
    client, gate = gateway.client(), gateway.gate()
    await clean_up_with(client, gate)
    task = gateway.start(client)
    await until(lambda: 'pause' in gateway.history, 'a pause')
    closing = asyncio.create_task(client.close())
    await gate.reached()
    await settle()

    task.cancel()
    await until(task.done, 'start() to end')
    assert not closing.done()
    gate.open()
    await ended(closing, 'close()')


@pytest.mark.asyncio
async def test_pauses_leave_nothing_behind(gateway, caplog):
    # pytest would keep the logged exceptions with all that their tracebacks refer to
    caplog.set_level('CRITICAL', logger='discord')
    gateway.hosts[DEFAULT] = None
    client = gateway.client()
    task = gateway.start(client)

    async def futures_after(pauses):
        await until(lambda: gateway.history.count('pause') >= pauses, f'{pauses} pauses')
        gc.collect()
        return sum(type(thing) is asyncio.Future for thing in gc.get_objects())

    before = await futures_after(5)
    assert await futures_after(55) < before + 25
    await closed(client, task)


@pytest.mark.asyncio
async def test_login_again_while_a_sharded_client_is_connected(gateway):
    client = gateway.client(ShardedClient, shard_count=1)
    task, first = await gateway.connected(client)
    await client.login('token')

    # connect() already waits for the shards' queue, so a new queue would only show the second time
    await first.send(RECONNECT)
    second = await gateway.connection(2, login=True)
    await second.client_reads()
    await second.send(RECONNECT)
    await gateway.connection(3, login=True)
    await closed(client, task)


@pytest.mark.asyncio
async def test_cleanup_calls_connect(gateway):
    client = gateway.client()
    await clean_up_with(client, lambda: client.connect())
    task, _ = await gateway.connected(client)

    await ended(asyncio.create_task(client.close()), 'close()')
    await ended(task, 'start() to return')


@pytest.mark.asyncio
async def test_start_after_close_without_clear(gateway):
    client = gateway.client()
    task, _ = await gateway.connected(client)
    await closed(client, task)

    with pytest.raises(RuntimeError, match='Session is closed'):
        await ended(gateway.start(client))


@pytest.mark.parametrize('method', ['connect', 'start'])
def test_closed_client_in_a_second_event_loop(monkeypatch, method):
    client = Client(intents=discord.Intents.none(), guild_ready_timeout=0.01)

    async def use():
        async with FakeGateway.run(monkeypatch) as gateway:
            task, _ = await gateway.connected(client)
            await closed(client, task)

    async def use_again():
        # There was no clear(), so the client is closed and there is nothing to do
        async with FakeGateway.run(monkeypatch) as gateway:
            if method == 'connect':
                await ended(asyncio.create_task(client.connect()), 'connect() to return')
            else:
                client.http.connector = aiohttp.TCPConnector(limit=0)
                await ended(gateway.start(client), 'start() to return')
                await client.http.close()
            assert gateway.history == []

    asyncio.run(use())
    asyncio.run(use_again())


def test_client_in_a_second_event_loop(monkeypatch):
    client = Client(intents=discord.Intents.none(), guild_ready_timeout=0.01)

    async def use():
        async with FakeGateway.run(monkeypatch) as gateway:
            if client.is_closed():
                reopen(client)
            async with client:
                task = gateway.start(client)
                await ended(asyncio.create_task(client.wait_until_ready()), 'wait_until_ready()')
                await closed(client, task)
            assert len(gateway.sessions) == 1

    for _ in range(2):
        asyncio.run(use())


@pytest.mark.filterwarnings('ignore:coroutine .* was never awaited:RuntimeWarning')
@pytest.mark.asyncio
async def test_dispatch_before_the_client_has_a_loop(gateway):
    class Listening(Client):
        async def on_song_end(self):
            pass

    with pytest.raises(AttributeError, match='loop attribute cannot be accessed'):
        gateway.client(Listening).dispatch('song_end')


@pytest.mark.asyncio
async def test_heartbeat_thread_ends_if_closing_times_out():
    async def time_out(code):
        raise asyncio.TimeoutError

    ws = types.SimpleNamespace(
        thread_id=threading.get_ident(), loop=asyncio.get_running_loop(), close=time_out, _max_heartbeat_timeout=-1.0
    )
    thread = KeepAliveHandler(ws=ws, interval=0.001, shard_id=None)
    thread.start()
    await until(lambda: not thread.is_alive(), 'the thread to end')


# All of it together


@pytest.mark.asyncio
async def test_from_the_first_connection_to_the_last(gateway):
    class Recorder(Client):
        def __init__(self, **options):
            super().__init__(**options)
            self.seen = []

        async def on_ready(self):
            self.seen.append('ready')

        async def on_disconnect(self):
            self.seen.append('disconnect')

        async def on_resumed(self):
            self.seen.append('resumed')

        async def on_message(self, message):
            self.seen.append(message.content)

    async def saw(*events):
        await until(lambda: len(client.seen) >= len(events), f'{events}, there was {client.seen}')
        assert client.seen == list(events)
        client.seen.clear()

    client = gateway.client(Recorder)
    gateway.hosts[DEFAULT] = gateway.hosts[RESUME_HOST] = beating(0.05)
    task, first = await gateway.connected(client)
    await saw('ready')
    session = gateway.sessions[0]
    await session.dispatch('MESSAGE_CREATE', message_data('one'))
    await saw('one')

    # The network fails, and something happens before the client is back
    first.abort()
    await session.dispatch('MESSAGE_CREATE', message_data('two'))
    await session.dispatch('MESSAGE_CREATE', message_data('three'))
    second = await gateway.connection(2, login=True)
    assert (second.path, second.login) == (RESUME_HOST, RESUME)
    await saw('disconnect', 'two', 'three', 'resumed')
    await session.dispatch('MESSAGE_CREATE', message_data('four'))
    await saw('four')
    await until(lambda: second.heartbeats >= 3, 'heartbeats')

    # Discord ends the session
    session.alive = False
    await second.send(INVALID_SESSION, False)
    third = await gateway.connection(3, login=True)
    assert (third.path, third.login) == (DEFAULT, IDENTIFY)
    await saw('disconnect', 'ready')
    await gateway.sessions[1].dispatch('MESSAGE_CREATE', message_data('five'))
    await saw('five')
    assert gateway.live == [third]
    assert gateway.history == [DEFAULT, RESUME_HOST, DEFAULT]

    await closed(client, task)
    await until(lambda: not third.open, 'the connection to close')
    assert third.close_code == 1000
    assert client.is_closed()
    assert not client.is_ready()
    await saw('disconnect')

    # The same client once more. It starts from nothing, also after a lost connection
    client.clear()
    assert not client.is_closed()
    task, fourth = await gateway.connected(client)
    assert (fourth.path, fourth.login) == (DEFAULT, IDENTIFY)
    await saw('ready')
    session = gateway.sessions[2]
    fourth.abort()
    await session.dispatch('MESSAGE_CREATE', message_data('six'))
    fifth = await gateway.connection(5, login=True)
    assert (fifth.path, fifth.login) == (RESUME_HOST, RESUME)
    assert fifth.data(RESUME)[0]['session_id'] == session.id
    await saw('disconnect', 'six', 'resumed')
    assert gateway.live == [fifth]

    await closed(client, task)
    await until(lambda: not fifth.open, 'the connection to close')
    assert fifth.close_code == 1000
    assert client.is_closed()
    await saw('disconnect')
