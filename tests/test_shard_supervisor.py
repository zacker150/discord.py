"""How AutoShardedClient keeps its shards connected, against a fake Discord. Grouped by the bug that a test is for."""

import asyncio
import contextlib
import gc
import logging
import math
import random
import sys
import threading
import time

import aiohttp
import pytest
import pytest_asyncio
from yarl import URL

import discord
from discord import app_commands
from discord.backoff import ExponentialBackoff
from discord.shard import EventItem, EventType

from fakes import clock, http, payloads
from fakes.clock import settle
from fakes.gateway import Gateway, Plan, Server

HEARTBEAT, IDENTIFY, PRESENCE, RESUME, RECONNECT, INVALID_SESSION = 1, 2, 3, 6, 7, 9

DEFAULT, RESUME_URL = '/gw', '/resume'

LIMIT = 10.0  # Seconds until a test gives up on something that should happen. It decides only when to fail.


async def until(condition, what='the condition'):
    """Wait for condition(). The time is real time, so clock.skip doesn't shorten it."""
    end = time.monotonic() + LIMIT
    while not condition():
        assert time.monotonic() < end, f'waited {LIMIT:.0f} s for {what}'
        await asyncio.sleep(0.002)


async def ended(task, what='the task to end'):
    """Wait until a task ends by itself. Returns its result, or raises its exception."""
    await until(task.done, what)
    return task.result()


class Gate(asyncio.Event):
    """Something that takes until set() is called. It also knows whether anybody has come that far."""

    def __init__(self):
        super().__init__()
        self._entered = False

    async def wait(self):
        self._entered = True
        return await super().wait()

    async def reached(self):
        await until(lambda: self._entered, 'the client to get to the gate')


class _Errors(logging.Handler):
    def __init__(self, errors):
        super().__init__(logging.ERROR)
        self._errors = errors

    def emit(self, record):
        # The library also logs each planned retry as an error
        if not record.msg.startswith('Attempting a reconnect'):
            self._errors.append(self.format(record))


class World:
    """The fake Discord and the clients of one test.

    The backoff of the clients takes `delay` seconds, and history has each pause between the attempts to connect.
    At the end the clients are closed. The test fails if there was an error in the background, or if a task, a thread,
    an HTTP session or a connection is still there after that.
    """

    server: Server

    def __init__(self):
        loop = asyncio.get_running_loop()
        # clock.skip replaces loop.time. These tests aren't about heartbeats, so Discord never misses one. Shards may
        # log in at the same time: no real time passes between two of them, so the second one can be the first to arrive
        self.gateway = Gateway(lambda: loop.time(), timeout=math.inf, max_concurrency=16)
        self.delay = 0.0
        self.errors = []  # what went wrong in the background. A test that expects an error takes it from here
        self.http_sessions = []  # every aiohttp session that the clients made
        self._gates = []
        self._clients = []
        self._starts = []
        self._serving = contextlib.ExitStack()
        self._threads = set(threading.enumerate())

    @classmethod
    @contextlib.asynccontextmanager
    async def run(cls, monkeypatch):
        self, loop = cls(), asyncio.get_running_loop()
        loop.set_exception_handler(
            lambda _, context: self.errors.append(f'in the event loop: {context["message"]}: {context.get("exception")!r}')
        )
        monkeypatch.setattr(threading, 'excepthook', lambda args: self.errors.append(f'in a thread: {args.exc_value!r}'))
        monkeypatch.setattr(ExponentialBackoff, 'delay', lambda _: self._pause())
        monkeypatch.setattr(random, 'uniform', self._short_pause)

        init = aiohttp.ClientSession.__init__

        def remember(session, *args, **kwargs):
            init(session, *args, **kwargs)
            self.http_sessions.append(session)

        monkeypatch.setattr(aiohttp.ClientSession, '__init__', remember)
        # Otherwise aiohttp itself repeats a failed request once
        monkeypatch.setattr(aiohttp.client, 'IDEMPOTENT_METHODS', frozenset())

        logger, handler = logging.getLogger('discord'), _Errors(self.errors)
        logger.addHandler(handler)
        try:
            self.rest = http.Rest(gateways=[self.gateway])
            async with Server(self.gateway) as self.server, http.server(self.rest):
                try:
                    yield self
                finally:
                    left = await self._clean_up()
        finally:
            logger.removeHandler(handler)
            loop.set_exception_handler(None)
        assert not self.errors, 'errors in the background:\n' + '\n'.join(self.errors)
        assert not left, f'left behind after closing: {left}'
        assert not self.server.plans, f'attempts that never came: {self.server.plans}'

    # Clients

    def client(self, cls, **options):
        client = cls(**{'intents': discord.Intents.none(), 'guild_ready_timeout': 0.01, **options})
        self.serve(client)
        return client

    def serve(self, client):
        self._serving.enter_context(self.server.serving(client, login=False))
        self._clients.append(client)

    def start(self, client, **options):
        """Run client.start() in a task."""
        task = asyncio.create_task(client.start(self.gateway.token, **options))
        self._starts.append(task)
        return task

    async def connected(self, client, **options):
        """Start a client and wait until it is ready. Returns the task of start()."""
        task = self.start(client, **options)
        await until(lambda: client.is_ready() or task.done(), 'the client to be ready')
        if task.done():
            task.result()
        assert client.is_ready(), 'start() returned before the client was ready'
        return task

    def gate(self):
        self._gates.append(Gate())
        return self._gates[-1]

    # Discord. A connection is a fakes.gateway.Wire

    @property
    def history(self):
        """The path of each attempt to connect, 'pause' for each backoff, 'short pause' after a refused session."""
        return [step if 'pause' in step else URL(step).path for step in self.server.history]

    @property
    def connections(self):
        return self.server.wires

    @property
    def sessions(self):
        return list(self.gateway.sessions.values())

    def everywhere(self, **plan):
        """What happens to all attempts from now on, except those with a plan of their own."""
        self.server.hosts = {path: Plan(**plan) for path in (DEFAULT, RESUME_URL)}

    async def connection(self, number, *, login=False):
        """Wait for the connection with this number, starting at 1, and perhaps until the client has logged in there."""
        await until(lambda: len(self.connections) >= number, f'connection {number}, there was {self.history}')
        connection = self.connections[number - 1]
        if login:
            await until(lambda: login_of(connection) or connection.closed, f'a login on connection {number}')
            assert login_of(connection), f'connection {number} was closed without a login'
        return connection

    def _pause(self):
        self.server.history.append('pause')
        return self.delay

    def _short_pause(self, shortest, longest):
        assert 0 < shortest < longest <= 5
        self.server.history.append('short pause')
        return self.delay

    # Cleaning up

    @staticmethod
    def _tasks():
        # On Windows a task waits for the next connection to each server. It stays as long as the server
        others = asyncio.all_tasks() - {asyncio.current_task()}
        return [task for task in others if 'accept_coro' not in repr(task)]

    def _left(self):
        threads = [thread for thread in threading.enumerate() if thread not in self._threads]
        sessions = [session for session in self.http_sessions if not session.closed]
        connections = [f'connection {n}' for n, wire in enumerate(self.connections, 1) if not wire.closed]
        return [*self._tasks(), *threads, *sessions, *connections]

    async def _clean_up(self):
        """Close the clients as a user would. Returns what is left after that, and ends it by force."""
        for gate in self._gates:
            gate.set()
        self.server.unblock()
        closing = [asyncio.create_task(client.close()) for client in self._clients if not client.is_closed()]
        with contextlib.suppress(AssertionError):
            await until(lambda: not self._left())
        left = [repr(thing) for thing in self._left()]

        if left:
            for thread in threading.enumerate():
                if thread not in self._threads:
                    getattr(thread, 'stop', lambda: None)()
            for connection in self.connections:
                await connection.abort()
            with contextlib.suppress(AssertionError):
                # Shard.reidentify can swallow a cancellation, so one may not be enough
                await until(lambda: not self._cancel_tasks())
            for session in self.http_sessions:
                await session.close()

        # A failed task that nobody asked for its result reports the error when it is deleted
        closing.clear()
        self._starts.clear()
        self._serving.close()
        gc.collect()
        await asyncio.sleep(0)
        return left

    def _cancel_tasks(self):
        tasks = self._tasks()
        for task in tasks:
            task.cancel()
        return tasks


@pytest_asyncio.fixture
async def world(monkeypatch):
    async with World.run(monkeypatch) as world:
        yield world


class Bot(discord.AutoShardedClient):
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
            await self.held[shard_id].wait()
        clock.skip(5)  # Discord allows a shard one IDENTIFY in 5 seconds. The library would wait for that here

    async def on_shard_connect(self, shard_id):
        self.seen.append(('connect', shard_id))

    async def on_shard_resumed(self, shard_id):
        self.seen.append(('resumed', shard_id))

    async def on_shard_disconnect(self, shard_id):
        self.seen.append(('disconnect', shard_id))


async def send(connection, op, data=None):
    """Discord sends something other than an event."""
    connection.conn.signal(op, data)
    await connection.flush()


async def close_with(connection, code):
    """Discord closes the connection."""
    connection.conn.close(code)
    await connection.flush()


def login_of(connection):
    """IDENTIFY, RESUME, or None if the client hasn't logged in yet."""
    return next((message['op'] for message in connection.conn.received if message['op'] in (IDENTIFY, RESUME)), None)


def shard_of(world, connection):
    """The shard that logged in on this connection."""
    if login_of(connection) == IDENTIFY:
        return connection.conn.data(IDENTIFY)[0]['shard'][0]
    return world.gateway.sessions[connection.conn.data(RESUME)[0]['session_id']].shard


def live(world, shard):
    """The open connections on which this shard is logged in, also if Discord has ended its session since."""
    return [c for c in world.connections if not c.closed and c.conn.sent and shard_of(world, c) == shard]


def logins(world, first=0):
    """What each connection from this one on sent to log in, and for which shard."""
    return [(login_of(c), shard_of(world, c)) for c in world.connections[first:] if login_of(c) is not None]


def close_codes(world, first=0):
    """What the client closed each connection from this one on with. 1006 if there was no close frame."""
    return [connection.conn.client_code for connection in world.connections[first:]]


async def all_closed(world):
    await until(lambda: all(connection.closed for connection in world.connections), 'the shards to close')


def is_up(world, client, shard):
    info = client.get_shard(shard)
    return info is not None and not info.is_closed() and info._parent.ws._logged_in and len(live(world, shard)) == 1


async def up(world, client, *shards, task=None):
    """Wait until these shards are connected. If the client stops instead, raise what stopped it."""
    await until(
        lambda: all(is_up(world, client, shard) for shard in shards) or (task is not None and task.done()),
        f'shards {shards} to be up, there was {world.history}',
    )
    if task is not None and task.done():
        task.result()
        pytest.fail('start() returned')


async def forget_connects(client, *shards):
    """Wait until the client has seen that these shards connected, and forget its events."""
    await until(lambda: {('connect', shard) for shard in shards} <= set(client.seen), f'on_shard_connect of {shards}')
    client.seen.clear()


async def started(world, shards=2, cls=Bot, reconnect=True, **options):
    """A client whose shards are all up. world.connections has the first connection of each shard, in order."""
    client = world.client(cls, shard_count=shards, **options)
    task = await world.connected(client, reconnect=reconnect)
    await up(world, client, *range(shards))
    await forget_connects(client, *range(shards))
    return client, task


async def close(client):
    await ended(asyncio.create_task(client.close()), 'close()')


async def closed(client, task):
    await close(client)
    await ended(task, 'start() to return')


def reopen(world, client, **options):
    """clear() a closed client and start it again."""
    client.clear()
    return world.start(client, **options)


def forget_launch_errors(world):
    """The library logs each failed launch attempt as an error. Returns how many there were."""
    launches = [error for error in world.errors if error.startswith('Failed to connect for shard_id')]
    world.errors[:] = [error for error in world.errors if error not in launches]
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
        await super().close(**options)
        await self.gate.wait()


def fail_sends_of(monkeypatch, client, shard, error):
    """Raise this error when the shard sends something on the connection that it has now."""

    async def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(client.get_shard(shard)._parent.ws.socket, 'send_str', fail)


async def wait_for_close_frame(world, monkeypatch, client, shard):
    """Make the closing of this shard last until Discord's end is aborted. Returns that connection.

    aiohttp waits for Discord's close frame only if nothing reads the connection. So the shard gets stuck in a reply.
    """
    gate, connection = world.gate(), live(world, shard)[0]

    async def stall(*args, **kwargs):
        await gate.wait()

    monkeypatch.setattr(client.get_shard(shard)._parent.ws.socket, 'send_str', stall)
    await send(connection, HEARTBEAT)
    await gate.reached()
    connection.pause()
    return connection


# ReconnectErrorKillsBot: the client stops if Discord drops a connection before HELLO


@pytest.mark.asyncio
async def test_attempt_that_is_dropped_before_hello_is_repeated(world):
    client, task = await started(world)
    world.server.plans.extend([Plan(refuse=0), Plan(first=4000)])
    await world.connections[1].abort()

    await world.connection(4, login=True)
    await up(world, client, 0, 1, task=task)
    assert len(live(world, 0)) == 1
    assert logins(world, 2) == [(RESUME, 1)]
    await until(lambda: ('resumed', 1) in client.seen, 'on_shard_resumed')
    assert client.seen == [('disconnect', 1)] * 3 + [('resumed', 1)]  # the loss, and one for each attempt that failed
    await closed(client, task)


@pytest.mark.parametrize('call', ['connect', 'reconnect'])
@pytest.mark.asyncio
async def test_user_call_that_is_dropped_before_hello_is_repeated(world, call):
    client, task = await started(world)
    shard = client.get_shard(1)
    await shard.disconnect()
    world.server.plans.extend([Plan(first=4000)])

    await getattr(shard, call)()
    await world.connection(4, login=True)
    await up(world, client, 0, 1, task=task)
    await closed(client, task)


# ConcurrentConnects: a shard gets two connections


@pytest.mark.asyncio
async def test_two_calls_open_one_connection(world):
    client, task = await started(world)
    shard, gate = client.get_shard(0), world.gate()
    await shard.disconnect()
    world.server.hosts[DEFAULT] = Plan(hello_gate=gate)

    calls = [asyncio.create_task(shard.connect()) for _ in range(2)]
    await gate.reached()
    await settle()
    gate.set()
    for call in calls:
        await ended(call, 'connect()')
    await up(world, client, 0, 1, task=task)
    assert len(world.connections) == 3
    await closed(client, task)


@pytest.mark.asyncio
async def test_call_during_an_automatic_reconnect_opens_no_connection(world):
    client, task = await started(world)
    gate = world.gate()
    world.server.hosts[RESUME_URL] = Plan(hello_gate=gate)
    await world.connections[0].abort()
    await gate.reached()

    call = asyncio.create_task(client.get_shard(0).connect())
    await settle()
    gate.set()
    await ended(call, 'connect()')
    await up(world, client, 0, 1, task=task)
    assert len(world.connections) == 3
    await closed(client, task)


# LockWaitIgnoresClose: start() goes on after close() while a call of the user connects a shard


@pytest.mark.asyncio
async def test_close_ends_start_while_a_call_connects_the_shard(world):
    client, task = await started(world)
    busy, hook = world.gate(), world.gate()
    world.server.plans.extend([Plan(hello_gate=busy)])
    await world.connections[1].abort()
    await busy.reached()
    await send(world.connections[0], INVALID_SESSION, False)  # an IDENTIFY has a hook, a RESUME doesn't
    await until(client.get_shard(0).is_closed, 'shard 0 to be lost')
    await settle()

    # The call has the lock of shard 0 when the client gets to the shard
    client.held[0] = hook
    call = asyncio.create_task(client.get_shard(0).connect())
    await hook.reached()
    busy.set()
    await up(world, client, 1, task=task)
    await settle()

    await closed(client, task)
    assert not call.done()
    hook.set()
    await ended(call, 'connect()')


@pytest.mark.parametrize('steps', range(5))
@pytest.mark.asyncio
async def test_start_that_is_cancelled_while_it_locks_a_shard_gives_the_lock_back(world, steps):
    client, task = await started(world)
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
async def test_start_that_is_cancelled_while_a_call_connects_the_shard_takes_no_lock(world, steps):
    client, task = await started(world)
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


async def with_a_stale_event(world):
    """Shard 0 is lost while the client is busy with shard 1, and the user connects it first.

    Returns the client, its start() and the gate that lets the client go on.
    """
    client, task = await started(world, 3)
    gate = world.gate()
    world.server.plans.extend([Plan(hello_gate=gate)])
    await world.connections[1].abort()
    await gate.reached()
    await world.connections[0].abort()
    await until(client.get_shard(0).is_closed, 'shard 0 to be lost')
    await settle()
    await client.get_shard(0).connect()
    await up(world, client, 0, task=task)
    return client, task, gate


async def let_it_go_on(world, client, task, gate):
    """The client has seen every event of shard 0 once it has connected shard 2, which asks for it last."""
    await send(world.connections[2], RECONNECT)
    await until(lambda: world.connections[2].closed, 'shard 2 to leave')
    gate.set()
    await up(world, client, 1, task=task)
    await until(lambda: logins(world).count((RESUME, 2)) == 1, 'shard 2 to resume')
    await up(world, client, 2, task=task)


@pytest.mark.asyncio
async def test_old_event_does_not_replace_a_healthy_connection(world):
    client, task, gate = await with_a_stale_event(world)
    before = live(world, 0)
    await let_it_go_on(world, client, task, gate)
    assert live(world, 0) == before
    assert len(world.connections) == 6
    await closed(client, task)


@pytest.mark.asyncio
async def test_old_event_does_not_undo_a_disconnect(world):
    client, task, gate = await with_a_stale_event(world)
    await client.get_shard(0).disconnect()
    await let_it_go_on(world, client, task, gate)
    assert client.get_shard(0).is_closed()
    assert len(world.connections) == 6
    await closed(client, task)


# SwallowedCancel: cancelling start() does nothing while a shard is connected again


@pytest.mark.parametrize('first', [[], [dict(refuse=0)]], ids=['at once', 'after a failed attempt'])
@pytest.mark.asyncio
async def test_start_can_be_cancelled_while_a_shard_reconnects(world, first):
    client, task = await started(world)
    gate = world.gate()
    world.server.plans.extend([*(Plan(**plan) for plan in first), Plan(hello_gate=gate)])
    await world.connections[0].abort()
    await gate.reached()

    task.cancel()
    await until(task.done, 'start() to end')
    assert task.cancelled()
    gate.set()
    await close(client)


# CancelledCallLosesShard: a shard stays down after a call for it was cancelled


@pytest.mark.parametrize('call', ['connect', 'reconnect'])
@pytest.mark.asyncio
async def test_cancelled_call_does_not_lose_the_shard(world, call):
    client, task = await started(world)
    shard, gate = client.get_shard(0), world.gate()
    if call == 'connect':
        await shard.disconnect()
    world.server.plans.extend([Plan(hello_gate=gate)])

    waiting = asyncio.create_task(getattr(shard, call)())
    await gate.reached()
    waiting.cancel()
    await until(waiting.done, 'the call to end')
    assert waiting.cancelled()
    await up(world, client, 0, 1, task=task)
    gate.set()
    await closed(client, task)


@pytest.mark.asyncio
async def test_cancelled_call_does_not_cut_a_pause_short(world):
    # Shard 0 is lost while the client waits for shard 1. So it already asks for an attempt when the call is cancelled
    client, task = await started(world)
    gates = [world.gate() for _ in range(2)]
    world.server.plans.extend([Plan(hello_gate=gate) for gate in gates])
    await world.connections[1].abort()
    await gates[0].reached()
    await world.connections[0].abort()
    await until(client.get_shard(0).is_closed, 'shard 0 to be lost')
    await settle()
    call = asyncio.create_task(client.get_shard(0).connect())
    await gates[1].reached()
    call.cancel()
    await until(call.done, 'the call to end')

    world.delay = 1000.0
    world.everywhere(refuse=0)
    world.server.history.clear()
    gates[0].set()
    await until(lambda: 'pause' in world.history, 'a pause')
    await settle()
    assert len(world.history) == 2  # one attempt and its pause
    gates[1].set()
    await closed(client, task)


# BackoffInSupervisor: the pause of one shard holds up all others, and the end of start()


async def with_a_shard_in_a_pause(world):
    """Shard 1 waits before its next attempt."""
    client, task = await started(world)
    world.delay = 1000.0
    world.server.plans.extend([Plan(refuse=0)])
    await world.connections[1].abort()
    await until(lambda: 'pause' in world.history, 'a pause')
    await settle()
    return client, task


@pytest.mark.asyncio
async def test_pause_of_one_shard_does_not_delay_another(world):
    client, task = await with_a_shard_in_a_pause(world)
    await send(world.connections[0], RECONNECT)
    await world.connection(3, login=True)
    await up(world, client, 0, task=task)
    assert world.history.count('pause') == 1
    assert client.get_shard(1).is_closed()
    await closed(client, task)


@pytest.mark.asyncio
async def test_close_ends_the_pause_of_a_shard(world):
    client, task = await with_a_shard_in_a_pause(world)
    await closed(client, task)


@pytest.mark.parametrize('error', [None, OSError('no network')], ids=['cut off', 'raises'])
@pytest.mark.asyncio
async def test_attempt_that_fails_after_close_leaves_no_pause_behind(world, error):
    client, task = await started(world)
    gate = client.held[0] = world.gate()

    async def hook(shard_id, *, initial=False):
        await gate.wait()
        if error is not None:
            raise error

    client.before_identify_hook = hook
    world.delay = 1000.0
    await send(world.connections[0], INVALID_SESSION, False)
    await gate.reached()
    await close(client)
    gate.set()
    await ended(task, 'start() to return')
    await settle()
    assert 'pause' not in world.history


# LaunchIgnoresClose: start() goes on after close() if a shard can't be launched


@pytest.mark.parametrize('answer', [dict(refuse=0), dict(refuse=503), dict(first=4000)], ids=['no answer', '503', 'dropped'])
@pytest.mark.asyncio
async def test_close_ends_the_launch(world, monkeypatch, answer):
    world.server.hosts[DEFAULT] = Plan(**answer)
    client = world.client(Bot, shard_count=2)
    dial, dialled = client.http.ws_connect, []

    async def count(*args, **kwargs):
        dialled.append(args)
        return await dial(*args, **kwargs)

    monkeypatch.setattr(client.http, 'ws_connect', count)
    task = world.start(client)
    await until(lambda: forget_launch_errors(world), 'a failed attempt')
    await settle()

    # Without another second passing: the client is in the pause before the next attempt. It can still dial in the cleanup
    await clean_up_with(client, settle)
    await close(client)
    await settle()
    assert task.done()
    task.result()
    assert len(dialled) == 1
    assert world.history == [DEFAULT]


@pytest.mark.asyncio
async def test_close_ends_a_launch_that_waits_for_discord(world):
    gate = world.gate()
    world.server.hosts[DEFAULT] = Plan(hello_gate=gate)
    client = world.client(Bot, shard_count=2)
    task = world.start(client)
    await gate.reached()

    await close(client)
    gate.set()
    await ended(task, 'start() to return')
    assert world.history == [DEFAULT]


# CancelledCloseStopsHalfway: a caller of close() that is cancelled stops the closing


@pytest.mark.asyncio
async def test_closing_goes_on_when_a_caller_is_cancelled(world):
    client, task = await started(world)
    gate = world.gate()
    await clean_up_with(client, gate.wait)
    # The one that starts the closing, and one that comes later
    for _ in range(2):
        caller = asyncio.create_task(client.close())
        await gate.reached()
        await settle()
        caller.cancel()
        await until(caller.done, 'a cancelled close() to end')
        assert caller.cancelled()
    gate.set()

    await closed(client, task)
    await all_closed(world)
    assert close_codes(world) == [1000, 1000]


@pytest.mark.asyncio
async def test_closing_goes_on_when_a_caller_is_cancelled_while_the_shards_close(world, monkeypatch):
    client, task = await started(world)
    connection = await wait_for_close_frame(world, monkeypatch, client, 0)
    first = asyncio.create_task(client.close())
    await until(lambda: world.connections[1].closed, 'shard 1 to close')
    first.cancel()
    await until(first.done, 'the first close() to end')
    assert not task.done()

    await connection.abort()
    await ended(task, 'start() to return')
    await closed(client, task)


# CloseWaitsForItself: close() never ends if a cleanup calls it. The fix for CancelledCloseStopsHalfway alone would cause it


@pytest.mark.parametrize('method', ['close', 'connect'])
@pytest.mark.asyncio
async def test_cleanup_calls_the_client(world, method):
    client, task = await started(world)
    await clean_up_with(client, lambda: getattr(client, method)())
    await closed(client, task)
    await all_closed(world)
    assert close_codes(world) == [1000, 1000]


# DeadResumeUrl: a shard dials a dead resume URL forever, and never the default gateway


@pytest.mark.parametrize('answer', [dict(first=4000), dict(login=4000)], ids=['before HELLO', 'after RESUME'])
@pytest.mark.asyncio
async def test_dead_resume_url_costs_one_attempt_per_reconnect(world, answer):
    client, task = await started(world)
    world.server.hosts[RESUME_URL] = Plan(**answer)
    connection = world.connections[1]
    for number in (4, 6, 8):
        world.server.history.clear()
        await send(connection, RECONNECT)
        connection = await world.connection(number, login=True)
        await up(world, client, 0, 1, task=task)
        assert (login_of(connection), shard_of(world, connection)) == (RESUME, 1)
        assert [step for step in world.history if step != 'pause'] == [RESUME_URL, DEFAULT]
    await closed(client, task)


@pytest.mark.asyncio
async def test_resume_url_that_resets_connections_is_given_up(world, monkeypatch):
    client, task = await started(world, 1)
    dial = client.http.ws_connect

    async def flaky(url, **kwargs):
        if URL(url).path == RESUME_URL:
            raise ConnectionResetError(54, 'reset')
        return await dial(url, **kwargs)

    monkeypatch.setattr(client.http, 'ws_connect', flaky)
    await send(world.connections[0], RECONNECT)
    connection = await world.connection(2, login=True)
    await up(world, client, 0, task=task)
    assert (connection.conn.url.path, login_of(connection)) == (DEFAULT, RESUME)
    await closed(client, task)


# ResumeUrlForgotten: a session that was resumed at the default gateway never goes back to its resume URL


def held(client, *shards):
    """The connections of these shards have held for long enough to count as ones that worked."""
    for shard in shards:
        client.shards[shard]._parent.ws._login_time -= 100


async def reconnected(world, client, connection, task):
    """Discord asks the shard to reconnect. Returns its next connection."""
    number, shard = len(world.connections) + 1, shard_of(world, connection)
    await send(connection, RECONNECT)
    connection = await world.connection(number, login=True)
    await up(world, client, shard, task=task)
    return connection


@pytest.mark.asyncio
async def test_session_keeps_its_resume_url_after_a_failed_attempt(world):
    client, task = await started(world)
    world.server.plans.extend([Plan(first=4000)])
    await send(world.connections[1], RECONNECT)
    connection = await world.connection(4, login=True)
    await up(world, client, 0, 1, task=task)
    assert (connection.conn.url.path, login_of(connection)) == (DEFAULT, RESUME)

    for _ in range(3):
        connection = await reconnected(world, client, connection, task)
        assert (connection.conn.url.path, login_of(connection)) == (RESUME_URL, RESUME)
    await closed(client, task)


@pytest.mark.asyncio
async def test_session_keeps_its_resume_url_after_a_fallback_was_dropped(world):
    client, task = await started(world, 1)
    # The resume URL answers 503, and the new session that the shard then asks for doesn't start
    world.server.plans.extend([Plan(refuse=503), Plan(login=4000)])
    await send(world.connections[0], RECONNECT)
    connection = await world.connection(3, login=True)
    await up(world, client, 0, task=task)
    assert login_of(connection) == RESUME

    connection = await reconnected(world, client, connection, task)
    assert (connection.conn.url.path, login_of(connection)) == (RESUME_URL, RESUME)
    await closed(client, task)


# NoBackoff: a shard reconnects with no pause if Discord accepts connections but drops each one


def steps(world):
    """What the shards did, without the addresses that they dialled."""
    return [step if 'pause' in step else 'attempt' for step in world.history]


@pytest.mark.parametrize(
    'answer, first_pause',
    [
        (dict(first=4000), 'pause'),
        (dict(login=4000), 'pause'),
        # Discord has given the session up. A new one can follow soon, but has to back off if it is refused too
        (dict(login=9), 'short pause'),
        (dict(first=4009), 'short pause'),
    ],
    ids=['drops', 'refuses', 'invalidates', 'has no session'],
)
@pytest.mark.asyncio
async def test_pause_after_each_attempt_that_did_not_log_in(world, answer, first_pause, caplog):
    caplog.set_level('INFO', logger='discord.shard')
    client, task = await started(world)
    world.server.plans.extend(Plan(**answer) for _ in range(3))
    world.server.history.clear()
    await send(world.connections[1], RECONNECT)

    await world.connection(6, login=True)
    await up(world, client, 0, 1, task=task)
    assert steps(world) == ['attempt', first_pause, 'attempt', 'pause', 'attempt', 'pause', 'attempt']
    messages = [message for message in caplog.messages if message.startswith('Attempting a reconnect for shard ID 1 in')]
    assert len(messages) == 3
    await closed(client, task)


@pytest.mark.parametrize('answer', [dict(login=9), dict(first=4009)], ids=['after RESUME', 'before HELLO'])
@pytest.mark.asyncio
async def test_refused_session_does_not_add_to_the_pauses_of_an_outage(world, answer):
    client, task = await started(world, 1)
    world.everywhere(refuse=0)
    await world.connections[0].abort()
    await until(lambda: world.history.count('pause') >= 6, 'failed attempts')
    world.server.plans.extend([Plan(**answer)])
    world.everywhere()

    await until(lambda: len(world.sessions) == 2, 'a new session')
    await up(world, client, 0, task=task)
    assert steps(world)[-4:] == ['pause', 'attempt', 'short pause', 'attempt']
    await closed(client, task)


@pytest.mark.asyncio
async def test_pause_when_the_network_resets_each_attempt(world, monkeypatch):
    client, task = await started(world, 1)
    dial, failures = client.http.ws_connect, [ConnectionResetError(54, 'reset')] * 3

    async def flaky(*args, **kwargs):
        if failures:
            raise failures.pop()
        return await dial(*args, **kwargs)

    monkeypatch.setattr(client.http, 'ws_connect', flaky)
    world.server.history.clear()
    await send(world.connections[0], RECONNECT)
    await world.connection(2, login=True)
    await up(world, client, 0, task=task)
    assert steps(world) == ['pause', 'pause', 'pause', 'attempt']
    await closed(client, task)


@pytest.mark.parametrize('request_', [(RECONNECT, None), (INVALID_SESSION, False)], ids=['RECONNECT', 'INVALID_SESSION'])
@pytest.mark.asyncio
async def test_connection_that_worked_is_replaced_without_a_pause(world, request_):
    client, task = await started(world, 1)
    connection = await reconnected(world, client, world.connections[0], task)
    assert login_of(connection) == RESUME
    held(client, 0)
    await send(connection, *request_)
    connection = await world.connection(3, login=True)
    await up(world, client, 0, task=task)
    assert login_of(connection) == (RESUME if request_[0] == RECONNECT else IDENTIFY)
    assert 'pause' not in world.history and 'short pause' not in world.history
    await closed(client, task)


@pytest.mark.asyncio
async def test_attempt_that_close_cuts_off_leaves_no_pause_behind(world):
    client, task = await started(world)
    gate = world.gate()
    world.delay = 1000.0
    world.server.plans.extend([Plan(hello_gate=gate)])
    await send(world.connections[0], RECONNECT)
    await gate.reached()
    await closed(client, task)
    await settle()
    assert 'pause' not in world.history
    gate.set()


# QueueStarvation: shards that keep failing keep another one from getting a turn


@pytest.mark.asyncio
async def test_shards_that_keep_failing_do_not_starve_another(world):
    client, task = await started(world, 4)
    gate = world.gate()

    # The client is busy with shard 0 while the others are lost
    world.server.plans.extend([Plan(hello_gate=gate)])
    await send(world.connections[0], RECONNECT)
    await gate.reached()
    world.everywhere(login=lambda op, data: 4000 if op == RESUME else None)
    for connection, request in zip(world.connections[1:4], [(INVALID_SESSION, False), (RECONNECT, None), (RECONNECT, None)]):
        await send(connection, *request)
        await until(lambda: connection.closed, 'the shard to leave')
    gate.set()

    await until(lambda: len(world.connections) >= 40 or task.done(), 'attempts')
    assert (IDENTIFY, 1) in logins(world, 4)[:10]
    world.everywhere()
    await up(world, client, *range(4), task=task)
    await closed(client, task)


@pytest.mark.asyncio
async def test_lost_shards_are_connected_in_order(world):
    client, task = await started(world, 7)
    gate = world.gate()
    world.server.plans.extend([Plan(hello_gate=gate)])
    await send(world.connections[0], RECONNECT)
    await gate.reached()
    for connection in world.connections[1:7]:
        await send(connection, RECONNECT)
        await until(lambda: connection.closed, 'the shard to leave')
    gate.set()

    await world.connection(14, login=True)
    await up(world, client, *range(7), task=task)
    assert logins(world, 7) == [(RESUME, shard) for shard in range(7)]
    await closed(client, task)


# SessionGivenUp: a shard starts a new session though Discord still has the old one


@pytest.mark.asyncio
async def test_outage_costs_no_session(world):
    client, task = await started(world, 4)
    world.everywhere(refuse=0)
    for connection in world.connections[:4]:
        await connection.abort()
    await until(lambda: world.history.count('pause') >= 12, 'failed attempts')
    world.everywhere()

    await world.connection(8, login=True)
    await up(world, client, *range(4), task=task)
    assert sorted(logins(world, 4)) == [(RESUME, shard) for shard in range(4)]
    await closed(client, task)


@pytest.mark.asyncio
async def test_network_error_costs_no_session(world, monkeypatch):
    client, task = await started(world)
    fail_sends_of(monkeypatch, client, 0, ConnectionResetError('the network is gone'))
    await send(world.connections[0], HEARTBEAT)

    await world.connection(3, login=True)
    await up(world, client, 0, 1, task=task)
    assert logins(world, 2) == [(RESUME, 0)]
    await closed(client, task)


@pytest.mark.asyncio
async def test_connect_on_a_lost_shard_costs_no_session(world):
    client, task, gate = await with_a_stale_event(world)
    assert logins(world, 3) == [(RESUME, 0)]
    gate.set()
    await up(world, client, 0, 1, 2, task=task)
    await closed(client, task)


@pytest.mark.parametrize('call', ['reconnect', 'disconnect'])
@pytest.mark.asyncio
async def test_leaving_a_connected_shard_ends_its_session(world, call):
    client, task = await started(world)
    shard = client.get_shard(0)
    await getattr(shard, call)()
    await until(lambda: world.connections[0].conn.client_code == 1000, 'the old connection to close')
    await shard.connect()
    await up(world, client, 0, 1, task=task)
    assert logins(world, 2) == [(IDENTIFY, 0)]
    await closed(client, task)


# ResumeWithoutSession: a shard sends RESUME without a session ID


@pytest.mark.asyncio
async def test_identify_if_the_connection_is_lost_before_ready(world):
    client, task = await started(world)
    world.server.plans.extend([Plan(login=4000)])
    await send(world.connections[0], INVALID_SESSION, False)

    await world.connection(4, login=True)
    await up(world, client, 0, 1, task=task)
    assert [login_of(connection) for connection in world.connections[2:]] == [IDENTIFY, IDENTIFY]
    await closed(client, task)


# ReconnectFalseIgnored: start(reconnect=False) repeats the launch of a shard forever


@pytest.mark.parametrize('shard', [0, 1])
@pytest.mark.parametrize(
    'answer, error, attribute, code',
    [
        (dict(refuse=503), aiohttp.WSServerHandshakeError, 'status', 503),
        (dict(first=4000), discord.ConnectionClosed, 'code', 4000),
    ],
    ids=['503', 'dropped'],
)
@pytest.mark.asyncio
async def test_failed_launch_ends_start_without_reconnect(world, shard, answer, error, attribute, code):
    world.server.plans.extend([Plan()] * shard + [Plan(**answer)])
    client = world.client(Bot, shard_count=2)
    task = world.start(client, reconnect=False)

    with pytest.raises(error) as caught:
        await ended(task, 'start() to raise')
    assert getattr(caught.value, attribute) == code
    assert client.is_closed()
    assert client.closes == 1
    assert world.history == [DEFAULT] * (shard + 1)


@pytest.mark.asyncio
async def test_launch_closed_with_1000_ends_start_quietly_without_reconnect(world):
    world.server.plans.extend([Plan(), Plan(first=1000)])
    client = world.client(Bot, shard_count=2)
    task = world.start(client, reconnect=False)

    await ended(task, 'start() to return')
    assert client.is_closed()
    assert client.closes == 1


@pytest.mark.parametrize('shard', [0, 1])
@pytest.mark.asyncio
async def test_close_during_the_launch_is_no_error_without_reconnect(world, shard):
    gate = world.gate()
    world.server.plans.extend([Plan()] * shard + [Plan(hello_gate=gate)])
    client = world.client(Bot, shard_count=2)
    task = world.start(client, reconnect=False)
    await gate.reached()

    await close(client)
    gate.set()
    await ended(task, 'start() to return')
    assert client.closes == 1


@pytest.mark.asyncio
async def test_repeated_launch_is_not_the_first_identify(world):
    # The first IDENTIFY of a client doesn't have to wait. A repeated one does
    class Hooked(discord.AutoShardedClient):
        calls = []

        async def before_identify_hook(self, shard_id, *, initial=False):
            self.calls.append((shard_id, initial))
            clock.skip(5)

    world.server.plans.extend([Plan(first=4000)])
    client = world.client(Hooked, shard_count=2)
    task = world.start(client)
    await until(lambda: forget_launch_errors(world), 'a failed attempt')
    await settle()
    clock.skip(5)
    await up(world, client, 0, 1, task=task)
    assert client.calls == [(0, False), (1, False)]
    await closed(client, task)


# LaunchRecursion: start() raises RecursionError after a long outage


@pytest.mark.asyncio
async def test_launch_survives_a_long_outage(world, monkeypatch):
    class Offline(aiohttp.TCPConnector):
        attempts = 0

        async def connect(self, req, *args, **kwargs):
            if req.url.path != DEFAULT:
                return await super().connect(req, *args, **kwargs)
            self.attempts += 1
            raise OSError('no network')

    connector, limit = Offline(limit=0), sys.getrecursionlimit()
    client = world.client(Bot, shard_count=1, connector=connector)
    task = world.start(client)
    await until(lambda: connector.attempts, 'an attempt')
    monkeypatch.setattr('discord.shard._log.exception', lambda *args: None)
    sys.setrecursionlimit(400)
    try:
        while connector.attempts < 500 and not task.done():
            clock.skip(5)
            await settle()
    finally:
        sys.setrecursionlimit(limit)
    forget_launch_errors(world)
    assert not task.done(), f'start() ended after {connector.attempts} attempts'
    await closed(client, task)


# OrphanConnection: a connection stays open after an error, and nobody reads it


@pytest.mark.asyncio
async def test_connection_is_closed_if_a_reply_fails(world, monkeypatch):
    client, task = await started(world)
    first = world.connections[0]
    fail_sends_of(monkeypatch, client, 0, ConnectionResetError('the network is gone'))
    await send(first, HEARTBEAT)

    await world.connection(3, login=True)
    await until(lambda: first.closed, 'the connection to close')
    await up(world, client, 0, 1, task=task)
    await closed(client, task)


@pytest.mark.asyncio
async def test_disconnect_event_does_not_wait_for_discord(world, monkeypatch):
    client, task = await started(world)
    first = world.connections[0]
    first.pause()
    fail_sends_of(monkeypatch, client, 0, ConnectionResetError('the network is gone'))
    await send(first, HEARTBEAT)

    # The shard waits for the answer to its close frame after that, and can be cancelled there
    await until(lambda: client.seen, 'on_shard_disconnect')
    assert client.seen == [('disconnect', 0)]
    await first.abort()
    await closed(client, task)


# HiddenError: start(reconnect=False) returns as if the client was closed on purpose


@pytest.mark.asyncio
async def test_start_raises_the_error_that_ended_it_without_reconnect(world):
    client, task = await started(world, reconnect=False)
    world.server.hosts[RESUME_URL] = Plan(refuse=0)
    await send(world.connections[0], RECONNECT)

    with pytest.raises(aiohttp.ServerDisconnectedError):
        await ended(task, 'start() to raise')
    assert client.is_closed()


@pytest.mark.asyncio
async def test_start_returns_if_discord_closes_normally_without_reconnect(world):
    client, task = await started(world, reconnect=False)
    await close_with(world.connections[0], 1000)
    await ended(task, 'start() to return')
    assert client.is_closed()


# ErrorAfterClose: start() raises an error, or calls close() again, though the client is already being closed


@pytest.mark.asyncio
async def test_call_for_a_shard_while_closing_does_not_make_start_raise(world):
    gate = world.gate()
    client, task = await started(world, connector=SlowConnector(gate))
    closing = asyncio.create_task(client.close())
    await gate.reached()

    await client.get_shard(1).connect()
    await settle()
    gate.set()
    await ended(closing, 'close()')
    await ended(task, 'start() to return')
    assert client.closes == 1


@pytest.mark.asyncio
async def test_call_for_a_shard_while_closing_opens_no_connection(world):
    client, task = await started(world)
    shard, gate = client.get_shard(1), world.gate()
    await shard.disconnect()
    await clean_up_with(client, gate.wait)
    closing = asyncio.create_task(client.close())
    await gate.reached()

    await shard.connect()
    assert len(world.connections) == 2
    gate.set()
    await ended(closing, 'close()')
    await ended(task, 'start() to return')


@pytest.mark.asyncio
async def test_fatal_code_while_closing_does_not_close_again(world):
    client, task = await started(world, reconnect=False)
    gate = world.gate()
    await clean_up_with(client, gate.wait)
    closing = asyncio.create_task(client.close())
    await gate.reached()

    await close_with(world.connections[0], 4014)
    await until(client.get_shard(0).is_closed, 'the shard to be lost')
    await settle()
    gate.set()
    await ended(closing, 'close()')
    await ended(task, 'start() to return')
    assert client.closes == 1


@pytest.mark.asyncio
async def test_error_from_just_before_close_does_not_make_start_raise(world):
    client, task = await started(world)
    shard = client.get_shard(0)._parent
    closing = asyncio.create_task(client.close())
    # This wakes start(), but close() has its turn first
    shard._queue_put(EventItem(EventType.terminate, shard, RuntimeError('an error of the shard')))
    await ended(closing, 'close()')
    await ended(task, 'start() to return')
    assert client.closes == 1


# CloseStopsOnError: closing stops halfway if a cleanup raises


@pytest.mark.asyncio
async def test_closing_goes_on_if_a_cleanup_raises(world):
    async def fail():
        raise ValueError('unload failed')

    client, task = await started(world)
    await clean_up_with(client, fail)
    with pytest.raises(ValueError, match='unload failed'):
        await close(client)

    await ended(task, 'start() to return')  # the error was for the caller of close()
    await all_closed(world)
    assert close_codes(world) == [1000, 1000]
    assert all(session.closed for session in world.http_sessions)
    assert not client.is_ready()


@pytest.mark.asyncio
async def test_closing_goes_on_if_it_is_cancelled(world, monkeypatch):
    # Every task is cancelled while a shard waits for Discord's close frame, as at the end of asyncio.run()
    client, task = await started(world)
    first = await wait_for_close_frame(world, monkeypatch, client, 0)
    closing = asyncio.create_task(client.close())
    await until(lambda: world.connections[1].closed, 'shard 1 to close')
    await settle()
    assert not closing.done()

    client._closing_task.cancel()
    await until(closing.done, 'close() to end')
    assert closing.cancelled()
    assert all(session.closed for session in world.http_sessions)
    assert not client.is_ready()
    await ended(task, 'start() to return')
    await first.abort()


@pytest.mark.asyncio
async def test_closing_goes_on_if_the_connector_raises(world):
    class Broken(aiohttp.TCPConnector):
        async def close(self, **options):
            await super().close(**options)
            raise ValueError('close failed')

    client, task = await started(world, connector=Broken(limit=0))
    with pytest.raises(ValueError, match='close failed'):
        await close(client)
    await ended(task, 'start() to return')
    assert not client.is_ready()


# SocketOpenedDuringClose: a connection that opens while the client closes is only cut off


@pytest.mark.parametrize('launch', [False, True], ids=['connect', 'launch'])
@pytest.mark.asyncio
async def test_connection_that_opens_while_closing_is_closed(world, monkeypatch, launch):
    client = world.client(Bot, shard_count=2)
    gate = world.gate()
    if launch:
        client.held[1] = gate
        task = world.start(client)
        await gate.reached()
        await up(world, client, 0)
    else:
        task = await world.connected(client)
        await up(world, client, 0, 1)
        await client.get_shard(1).disconnect()
        client.held[1] = gate
        call = asyncio.create_task(client.get_shard(1).connect())
        await gate.reached()

    # Shard 0 waits for Discord's close frame, so the closing is over the list of shards and before the HTTP session
    first = await wait_for_close_frame(world, monkeypatch, client, 0)
    last = world.connections[-1]
    closing = asyncio.create_task(client.close())
    await settle()
    assert not closing.done()
    gate.set()
    await until(lambda: last.closed, 'the new connection to close')
    assert last.conn.client_code == 1000
    assert not closing.done()

    await first.abort()
    await ended(closing, 'close()')
    await ended(task, 'start() to return')
    if not launch:
        await ended(call, 'connect()')


# CancelledDisconnect: a shard stays open if its disconnect() is cancelled at once, and nobody reads it


@pytest.mark.asyncio
async def test_cancelled_disconnect_closes_the_shard(world):
    client, task = await started(world)
    first = world.connections[0]
    call = asyncio.create_task(client.get_shard(0).disconnect())
    await asyncio.sleep(0)  # up to the point where it waits for the reader to leave
    call.cancel()
    await until(call.done, 'disconnect() to end')
    assert call.cancelled()

    await until(lambda: first.closed, 'the connection to close')
    assert first.conn.client_code == 1000
    assert client.get_shard(0).is_closed()
    await until(lambda: client.seen, 'on_shard_disconnect')
    assert client.seen == [('disconnect', 0)]
    await closed(client, task)


# ReturnsWhileClosing: start() returns while the client still closes, so clear() can't follow


async def returns_once_closed(world, client, task, go_on):
    """`await client.start(token); client.clear()`, while something else closes the client."""
    gate = world.gate()
    await clean_up_with(client, gate.wait)
    closing = asyncio.create_task(client.close())
    await gate.reached()
    go_on.set()
    await settle()
    assert not task.done()

    async def restart():
        await task
        client.clear()  # at once, without another await

    restarting = asyncio.create_task(restart())
    gate.set()
    await ended(restarting, 'start() and clear()')
    await ended(closing, 'close()')


@pytest.mark.asyncio
async def test_start_returns_after_the_closing_while_a_shard_reconnects(world):
    client, task = await started(world)
    gate = world.gate()
    world.server.plans.extend([Plan(hello_gate=gate, first=4000)])
    await send(world.connections[0], RECONNECT)
    await gate.reached()
    await returns_once_closed(world, client, task, gate)


@pytest.mark.asyncio
async def test_start_returns_after_the_closing_while_a_shard_launches(world):
    gate = world.gate()
    world.server.plans.extend([Plan(hello_gate=gate, first=4000)])
    client = world.client(Bot, shard_count=2)
    task = world.start(client)
    await gate.reached()
    await returns_once_closed(world, client, task, gate)


def test_connect_on_a_closed_client_returns_in_another_event_loop(monkeypatch):
    client = Bot(intents=discord.Intents.none(), shard_count=2, guild_ready_timeout=0.01)

    async def use():
        async with World.run(monkeypatch) as world:
            world.serve(client)
            task = await world.connected(client)
            await closed(client, task)

    async def use_again():
        async with World.run(monkeypatch) as world:
            world.serve(client)
            await ended(asyncio.create_task(client.connect()), 'connect() to return')
            assert world.history == []

    asyncio.run(use())
    asyncio.run(use_again())


# OldOpeningSurvives: a start() from before clear() goes on in the reopened client


async def reopened_while_held(world, launch, run=None):
    """close(), clear() and start() while an attempt of the first start() is in before_identify_hook.

    The attempt then goes on, or does run(). Returns the client, the old start(), the new one and the gate of the attempt.
    """
    gate, client = world.gate(), world.client(Bot, shard_count=2)

    async def held(shard_id, *, initial=False):
        await gate.wait()
        if run is not None:
            await run()
        clock.skip(5)

    if launch:
        client.before_identify_hook = held
        old = world.start(client)
    else:
        old = await world.connected(client)
        await up(world, client, 0, 1)
        client.before_identify_hook = held
        await send(world.connections[0], INVALID_SESSION, False)
    await gate.reached()
    await close(client)
    assert not old.done()

    del client.before_identify_hook
    client.seen.clear()
    new = reopen(world, client)
    await up(world, client, 0, 1, task=new)
    await forget_connects(client, 0, 1)
    return client, old, new, gate


@pytest.mark.parametrize('launch', [True, False], ids=['launch', 'reconnect'])
@pytest.mark.asyncio
async def test_start_from_before_clear_ends(world, launch):
    client, old, new, gate = await reopened_while_held(world, launch)
    count = len(world.connections)
    gate.set()
    await ended(old, 'the old start() to end')
    await settle()
    assert len(world.connections) == count
    await up(world, client, 0, 1, task=new)
    await closed(client, new)


# An error that the library expects leads to another attempt, and any other one ends start()
@pytest.mark.parametrize('error', [OSError('no network'), TypeError('a bug in the hook')], ids=['expected', 'unexpected'])
@pytest.mark.asyncio
async def test_attempt_from_before_clear_is_quiet(world, error):
    async def fail():
        raise error

    client, old, new, gate = await reopened_while_held(world, False, fail)
    gate.set()
    await ended(old, 'the old start() to end')
    await settle()
    assert client.seen == [] and not new.done()
    await closed(client, new)


@pytest.mark.asyncio
async def test_old_start_does_not_wait_for_the_next_closing(world):
    client, old, new, gate = await reopened_while_held(world, False)
    cleanup = world.gate()
    await clean_up_with(client, cleanup.wait)
    closing = asyncio.create_task(client.close())
    await cleanup.reached()
    gate.set()
    await ended(old, 'the old start() to end')
    assert not closing.done()
    cleanup.set()
    await ended(closing, 'close()')
    await ended(new, 'start() to return')


# OldShardSurvives: a shard from before clear() connects in the reopened client


@pytest.mark.asyncio
async def test_clear_forgets_the_shards_of_a_closed_client(world):
    client, task = await started(world)
    await closed(client, task)
    assert sorted(client.shards) == [0, 1]
    client.clear()
    assert client.shards == {}
    await close(client)


@pytest.mark.parametrize('call', ['connect', 'reconnect'])
@pytest.mark.asyncio
async def test_shard_from_before_clear_stays_closed(world, call):
    client, task = await started(world)
    old = client.get_shard(0)
    await closed(client, task)
    task = reopen(world, client)
    await up(world, client, 0, 1, task=task)

    await getattr(old, call)()
    await settle()
    assert old.is_closed()
    assert len(world.connections) == 4
    await closed(client, task)


@pytest.mark.parametrize('held', ['before HELLO', 'in the hook'])
@pytest.mark.asyncio
async def test_attempt_of_a_shard_from_before_clear_ends(world, held):
    class Hasty(aiohttp.TCPConnector):
        async def close(self, **options):
            # As in aiohttp 3.10, this doesn't wait until the connections are gone
            asyncio.ensure_future(super().close(**options))

    client, task = await started(world, connector=Hasty(limit=0))
    shard, gate = client.get_shard(0), world.gate()
    await shard.disconnect()
    await until(lambda: client.seen, 'on_shard_disconnect')
    client.seen.clear()

    if held == 'before HELLO':
        world.server.plans.append(Plan(first=None))
        call = asyncio.create_task(shard.connect())
        await (await world.connection(3)).seen()
    else:
        client.held[0] = gate
        call = asyncio.create_task(shard.connect())
        await gate.reached()
    await client.close()
    client.clear()  # at once, before the attempt has noticed that its connection is gone
    gate.set()
    await ended(call, 'connect()')
    await ended(task, 'start() to return')
    await settle()
    assert client.seen == []
    assert 'pause' not in world.history


@pytest.mark.asyncio
async def test_shard_is_read_until_it_is_closed(world):
    client, task = await started(world, 1)
    connection, gate = world.connections[0], world.gate()
    await clean_up_with(client, gate.wait)
    closing = asyncio.create_task(client.close())
    await gate.reached()
    for _ in range(2):
        answers = len(connection.conn.data(HEARTBEAT))
        await send(connection, HEARTBEAT)
        await until(lambda: len(connection.conn.data(HEARTBEAT)) > answers, 'the answer to a heartbeat request')
    gate.set()
    await ended(closing, 'close()')
    await ended(task, 'start() to return')


# ClearDuringClose: the closing goes on in a client that was cleared meanwhile. The gateway client's fixes cover it


@pytest.mark.asyncio
async def test_clear_while_closing_keeps_the_shards(world):
    client, task = await started(world)
    gate = world.gate()
    await clean_up_with(client, gate.wait)
    closing = asyncio.create_task(client.close())
    await gate.reached()
    with pytest.raises(discord.ClientException):
        client.clear()
    assert sorted(client.shards) == [0, 1]
    gate.set()
    await ended(closing, 'close()')
    await ended(task, 'start() to return')
    await all_closed(world)
    assert close_codes(world) == [1000, 1000]


# PresenceDuringLaunch: change_presence() raises if a shard is launched meanwhile


@pytest.mark.asyncio
async def test_change_presence_during_the_launch(world):
    client = world.client(Bot, shard_count=2)
    gate = client.held[1] = world.gate()
    task = world.start(client)
    await gate.reached()
    await up(world, client, 0)
    async with client.get_shard(0)._parent.ws._rate_limiter.lock:  # as when the shard is rate limited
        call = asyncio.create_task(client.change_presence())
        await settle()
        gate.set()
        await up(world, client, 0, 1, task=task)
    await ended(call, 'change_presence()')
    await closed(client, task)


async def guild_of(world, client, shard):
    """The bot joins a guild of this shard, and is online there."""
    id = shard + 6 << 22  # with one, two or three shards
    presence = dict(user={'id': world.gateway.user['id']}, status='online', activities=[], client_status={})
    member = payloads.member(world.gateway.user['id'], user=world.gateway.user)
    world.gateway.join(payloads.guild(id, members=[member], presences=[presence]))
    await world.server.flush()
    await until(lambda: client.get_guild(id) is not None, 'the guild')
    guild = client.get_guild(id)
    assert (guild.shard_id, guild.me.status) == (shard, discord.Status.online)
    return guild


@pytest.mark.asyncio
async def test_change_presence_during_the_launch_leaves_the_guilds_of_a_new_shard(world):
    client = world.client(Bot, shard_count=2, intents=discord.Intents(guilds=True))
    gate = client.held[1] = world.gate()
    task = world.start(client)
    await gate.reached()
    await up(world, client, 0)
    old = await guild_of(world, client, 0)
    async with client.get_shard(0)._parent.ws._rate_limiter.lock:  # as when the shard is rate limited
        call = asyncio.create_task(client.change_presence(status=discord.Status.idle))
        await settle()
        gate.set()
        await up(world, client, 0, 1, task=task)
        new = await guild_of(world, client, 1)
    await ended(call, 'change_presence()')
    assert (old.me.status, new.me.status) == (discord.Status.idle, discord.Status.online)
    await closed(client, task)


@pytest.mark.asyncio
async def test_change_presence_that_fails_at_a_shard_updates_the_guilds_of_those_before(world):
    client, task = await started(world, 3, intents=discord.Intents(guilds=True))
    guilds = [await guild_of(world, client, shard) for shard in range(3)]
    await client.get_shard(1).disconnect()
    with pytest.raises(aiohttp.ClientConnectionResetError):
        await client.change_presence(status=discord.Status.idle, activity=discord.Game('chess'))
    assert [guild.me.status for guild in guilds] == [discord.Status.idle, discord.Status.online, discord.Status.online]
    assert [len(guild.me.activities) for guild in guilds] == [1, 0, 0]
    await until(lambda: live(world, 0)[0].conn.data(PRESENCE), 'the presence of shard 0')
    assert live(world, 2)[0].conn.data(PRESENCE) == []
    await closed(client, task)


# LatePresence: change_presence() for all shards writes an older presence over a newer one


async def presence_of(world, shard):
    """The last one that Discord got from this shard."""
    await world.server.flush()
    connection = live(world, shard)[0]
    await until(lambda: connection.conn.data(PRESENCE), 'a presence')
    return connection.conn.data(PRESENCE)[-1]['status']


@pytest.mark.asyncio
async def test_change_presence_of_one_shard_while_another_waits(world):
    client, task = await started(world, 2, intents=discord.Intents(guilds=True))
    guilds = [await guild_of(world, client, shard) for shard in range(2)]
    async with client.get_shard(1)._parent.ws._rate_limiter.lock:  # as when the shard is rate limited
        call = asyncio.create_task(client.change_presence(status=discord.Status.idle))
        await settle()
        assert [guild.me.status for guild in guilds] == [discord.Status.idle, discord.Status.online]
        await client.change_presence(status=discord.Status.dnd, shard_id=0)
    await ended(call, 'change_presence()')
    assert [await presence_of(world, shard) for shard in range(2)] == ['dnd', 'idle']
    assert [guild.me.status for guild in guilds] == [discord.Status.dnd, discord.Status.idle]
    await closed(client, task)


@pytest.mark.asyncio
async def test_change_presence_from_before_clear_leaves_the_new_cache(world):
    client, task = await started(world, 2, intents=discord.Intents(guilds=True))
    await guild_of(world, client, 0)
    async with client.get_shard(1)._parent.ws._rate_limiter.lock:  # as when the shard is rate limited
        call = asyncio.create_task(client.change_presence(status=discord.Status.idle))
        await settle()
        await closed(client, task)
        client.clear()
        task = await world.connected(client)
        guild = client.guilds[0]
        before = guild.me.status
    with pytest.raises(aiohttp.ClientConnectionResetError):
        await ended(call, 'change_presence()')
    assert client.guilds[0] is guild and guild.me.status == before != discord.Status.idle
    await closed(client, task)


class CountedGuilds(dict):
    looks = 0

    def values(self):
        for guild in super().values():
            self.looks += 1
            yield guild


@pytest.mark.asyncio
async def test_change_presence_looks_at_each_guild_once(world):
    """A big bot has hundreds of shards and hundreds of thousands of guilds."""
    client, task = await started(world, 3, intents=discord.Intents(guilds=True))
    guilds = [await guild_of(world, client, shard) for shard in range(3)]
    client._connection._guilds = counted = CountedGuilds(client._connection._guilds)
    await client.change_presence(status=discord.Status.idle)
    assert counted.looks == 3
    assert [guild.me.status for guild in guilds] == [discord.Status.idle] * 3
    await closed(client, task)


@pytest.mark.asyncio
async def test_change_presence_reaches_a_guild_that_arrives_while_a_shard_waits(world):
    client, task = await started(world, 2, intents=discord.Intents(guilds=True))
    old = await guild_of(world, client, 0)
    async with client.get_shard(1)._parent.ws._rate_limiter.lock:  # as when the shard is rate limited
        call = asyncio.create_task(client.change_presence(status=discord.Status.idle))
        await settle()
        assert old.me.status is discord.Status.idle
        new = await guild_of(world, client, 1)
    await ended(call, 'change_presence()')
    assert new.me.status is discord.Status.idle
    await closed(client, task)


# OldDiscoveryCounts: an old connect() gives the reopened client another number of shards


async def asking(world, client):
    """The client has asked how many shards to use. It gets the answer once the gate opens."""
    ask, gate = client.http.get_bot_gateway, world.gate()

    async def ask_slowly():
        client.http.get_bot_gateway = ask
        reply = await ask()
        await gate.wait()
        return reply

    client.http.get_bot_gateway = ask_slowly
    task = world.start(client)
    await gate.reached()
    return task, gate


@pytest.mark.asyncio
async def test_number_of_shards_after_close_is_ignored(world):
    client = world.client(Bot)
    old, gate = await asking(world, client)
    await ended(asyncio.create_task(client.close()), 'close()')
    gate.set()
    await ended(old, 'start() to end')
    assert client.shard_count is None
    client.clear()

    world.rest.shards = 2
    new = await world.connected(client)
    assert sorted(client.shards) == [0, 1]
    await closed(client, new)


@pytest.mark.asyncio
async def test_number_of_shards_from_before_clear_is_ignored(world):
    client = world.client(Bot, intents=discord.Intents(guilds=True))
    old, gate = await asking(world, client)
    await ended(asyncio.create_task(client.close()), 'close()')
    client.clear()

    world.rest.shards = 2
    new = await world.connected(client)
    gate.set()
    await ended(old, 'the old start() to end')
    assert (client.shard_count, client._connection.shard_count) == (2, 2)
    assert sorted(client.shards) == list(client._connection.shard_ids) == [0, 1]
    guild = await guild_of(world, client, 1)
    assert client._get_websocket(guild.id) is client._get_websocket(shard_id=1)
    await client.change_presence(shard_id=1, status=discord.Status.idle)
    assert guild.me.status is discord.Status.idle
    await closed(client, new)


# What has to stay as it is


@pytest.mark.parametrize(
    'answer', [dict(login=9), dict(first=4007), dict(first=4009)], ids=['INVALID_SESSION', '4007', '4009']
)
@pytest.mark.asyncio
async def test_refused_session_is_given_up(world, answer):
    client, task = await started(world)
    world.server.plans.extend([Plan(**answer)])
    await send(world.connections[0], RECONNECT)
    connection = await world.connection(4, login=True)
    await up(world, client, 0, 1, task=task)
    assert (connection.conn.url.path, login_of(connection)) == (DEFAULT, IDENTIFY)
    assert len(world.sessions) == 3
    await closed(client, task)


@pytest.mark.parametrize('answer', [dict(refuse=0), dict(refuse=404), dict(first=None)], ids=['refuses', '404', 'silent'])
@pytest.mark.asyncio
async def test_unreachable_resume_url_is_given_up(world, answer):
    client, task = await started(world, 1)
    world.server.hosts[RESUME_URL] = Plan(**answer)
    await send(world.connections[0], RECONNECT)
    if 'first' in answer:
        await (await world.connection(2)).seen()
        clock.skip(61)
    await until(lambda: logins(world, 1), 'a login')
    await up(world, client, 0, task=task)
    assert world.connections[-1].conn.url.path == DEFAULT
    await closed(client, task)


@pytest.mark.asyncio
async def test_clear_while_connected_keeps_the_shards(world):
    client, task = await started(world)
    client.clear()
    assert sorted(client.shards) == [0, 1]
    await reconnected(world, client, world.connections[0], task)
    await up(world, client, 0, 1, task=task)
    await closed(client, task)
    await all_closed(world)
    assert close_codes(world, 1) == [1000, 1000]


@pytest.mark.parametrize('own_loop', [False, True])
@pytest.mark.asyncio
async def test_dispatch_from_another_thread(world, own_loop):
    class Listening(Bot):
        async def on_song_end(self):
            self.seen.append((asyncio.get_running_loop(), threading.get_ident()))

    async def in_own_loop():
        client.dispatch('song_end')

    client, task = await started(world, cls=Listening)
    target = (lambda: asyncio.run(in_own_loop())) if own_loop else (lambda: client.dispatch('song_end'))
    thread = threading.Thread(target=target)
    thread.start()
    await until(lambda: client.seen, 'on_song_end')
    await until(lambda: not thread.is_alive(), 'the thread')
    assert client.seen == [(asyncio.get_running_loop(), threading.get_ident())]
    await closed(client, task)


@pytest.mark.asyncio
async def test_dispatch_after_close_and_clear(world):
    class Listening(Bot):
        async def on_song_end(self, when):
            self.seen.append(when)

    client, task = await started(world, cls=Listening)
    await closed(client, task)
    client.seen.clear()
    client.dispatch('song_end', 'closed')
    client.clear()
    client.dispatch('song_end', 'cleared')
    await until(lambda: len(client.seen) == 2, 'on_song_end')
    assert client.seen == ['closed', 'cleared']
    await close(client)


@pytest.mark.asyncio
async def test_connector_of_the_user_is_kept(world):
    connectors = [aiohttp.TCPConnector(limit=0) for _ in range(2)]
    client, task = await started(world, connector=connectors[0])
    await closed(client, task)
    client.clear()
    with pytest.raises(RuntimeError):
        await client.login('token')
    assert client.http.connector is connectors[0]

    client.http.connector = connectors[1]
    task = world.start(client)
    await up(world, client, 0, 1, task=task)
    assert client.http.connector is connectors[1]
    await closed(client, task)


# All of it together


@pytest.mark.asyncio
async def test_from_the_first_launch_to_the_last(world):
    async def saw(*events):
        """These events, in any order. Each shard goes its own way."""
        await until(lambda: len(client.seen) >= len(events), f'{events}, there was {client.seen}')
        await settle()
        assert sorted(client.seen) == sorted(events)
        client.seen.clear()

    async def everyone_is_back(first):
        await world.connection(first + 3, login=True)
        await up(world, client, 0, 1, 2, task=task)

    client = world.client(Bot, shard_count=3)
    task = await world.connected(client)
    await up(world, client, 0, 1, 2, task=task)
    assert logins(world) == [(IDENTIFY, 0), (IDENTIFY, 1), (IDENTIFY, 2)]
    await saw(('connect', 0), ('connect', 1), ('connect', 2))

    # Discord drops one shard. It resumes, and the others don't notice
    others = [world.connections[0], world.connections[2]]
    await close_with(world.connections[1], 4000)
    connection = await world.connection(4, login=True)
    await up(world, client, 0, 1, 2, task=task)
    assert (connection.conn.url.path, login_of(connection), shard_of(world, connection)) == (RESUME_URL, RESUME, 1)
    assert not any(other.closed for other in others)
    assert world.history == [DEFAULT] * 3 + [RESUME_URL]
    await saw(('disconnect', 1), ('resumed', 1))

    # An outage. Everyone is lost, and resumes when Discord is back
    world.everywhere(refuse=0)
    for connection in [live(world, shard)[0] for shard in range(3)]:
        await connection.abort()
    await until(lambda: world.history.count('pause') >= 9, 'failed attempts')
    world.everywhere()
    await everyone_is_back(4)
    assert sorted(logins(world, 4)) == [(RESUME, 0), (RESUME, 1), (RESUME, 2)]
    assert len(world.sessions) == 3
    await until(lambda: [event for event, _ in client.seen].count('resumed') == 3, 'every shard to resume')
    client.seen.clear()  # each failed attempt is a disconnect, too

    # Discord has forgotten a session. That shard starts a new one after a short pause
    held(client, 0, 1, 2)
    world.server.history.clear()
    world.sessions[2].alive = False
    connection = live(world, 2)[0]
    await send(connection, RECONNECT)
    connection = await world.connection(9, login=True)
    await up(world, client, 0, 1, 2, task=task)
    assert logins(world, 7) == [(RESUME, 2), (IDENTIFY, 2)]
    assert world.history == [RESUME_URL, 'short pause', DEFAULT]
    assert connection.conn.session is world.sessions[3]
    await until(lambda: ('connect', 2) in client.seen, 'on_shard_connect')
    client.seen.clear()

    last = [live(world, shard)[0] for shard in range(3)]
    await closed(client, task)
    await all_closed(world)
    assert [c.conn.client_code for c in last] == [1000] * 3
    assert client.is_closed()
    assert not client.is_ready()

    # The same client once more. It starts from nothing
    client.clear()
    assert not client.is_closed()
    assert client.shards == {}
    task = await world.connected(client)
    await up(world, client, 0, 1, 2, task=task)
    assert logins(world, 9) == [(IDENTIFY, 0), (IDENTIFY, 1), (IDENTIFY, 2)]
    await saw(('connect', 0), ('connect', 1), ('connect', 2))
    await reconnected(world, client, live(world, 1)[0], task)
    await saw(('disconnect', 1), ('resumed', 1))
    await closed(client, task)
