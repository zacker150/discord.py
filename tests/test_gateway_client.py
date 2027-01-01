"""How a client connects, resumes, reconnects and closes, against a fake Discord. Grouped by the bug that a test is for."""

import asyncio
import concurrent.futures
import contextlib
import gc
import itertools
import json
import logging
import math
import random
import sys
import threading
import time
import types

import aiohttp
import pytest
import pytest_asyncio
import yarl

import discord
from discord import app_commands
from discord.backoff import ExponentialBackoff
from discord.ext import commands
from discord.gateway import KeepAliveHandler
from fakes import clock, http, payloads
from fakes.clock import settle
from fakes.gateway import Gateway, Plan, Server

HEARTBEAT, IDENTIFY, RESUME, RECONNECT, INVALID_SESSION = 1, 2, 6, 7, 9

DEFAULT, RESUME_HOST = '/gw', '/resume'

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


async def send(wire, op, data=None):
    """Discord asks for a heartbeat or a reconnect, or ends the session."""
    wire.conn.signal(op, data)
    await wire.flush()


async def hang_up(wire, code):
    """Discord closes the connection."""
    wire.conn.close(code)
    await wire.flush()


def path(wire):
    return wire.conn.url.path


def login(wire):
    """IDENTIFY, RESUME, or None if the client hasn't logged in yet."""
    return next((message['op'] for message in wire.conn.received if message['op'] in (IDENTIFY, RESUME)), None)


def heartbeats(wire):
    return len(wire.conn.data(HEARTBEAT))


class Gate:
    """Something that takes until open() is called."""

    def __init__(self):
        self._entered = asyncio.Event()
        self._open = asyncio.Event()

    async def __call__(self):
        self._entered.set()
        await self._open.wait()

    async def reached(self):
        await until(self._entered.is_set, 'the client to get to the gate')

    def open(self):
        self._open.set()


class Waits:
    async def before_identify_hook(self, shard_id, *, initial=False):
        clock.skip(5)  # Discord allows one IDENTIFY in 5 seconds


class Client(Waits, discord.Client):
    pass


class ShardedClient(Waits, discord.AutoShardedClient):
    pass


class Errors(logging.Handler):
    def __init__(self, errors):
        super().__init__(logging.ERROR)
        self._errors = errors

    def emit(self, record):
        # The library also logs each planned retry as an error
        if not record.msg.startswith('Attempting a reconnect'):
            self._errors.append(self.format(record))


class World:
    """Real clients on tests/fakes, over real sockets. It also looks after what they leave behind.

    It replaces the lengths of the library's pauses, and closes the clients at the end. It fails the test if there was
    an error in the background, or if a task, a thread, an HTTP session or a socket is still there after that.
    """

    def __init__(self):
        loop = asyncio.get_running_loop()
        # clock.skip replaces loop.time. No timeout, because no heartbeats are sent in the time that a test skips
        self.gateway = Gateway(lambda: loop.time(), timeout=math.inf)
        self.server = Server(self.gateway)
        self.delay = 0.0  # what the client's backoff waits
        self.errors = []  # what went wrong in the background
        self.http_sessions = []  # every aiohttp session that the clients made
        self._gates = []
        self._clients = []
        self._starts = []
        self._threads = set(threading.enumerate())
        self._serving = contextlib.ExitStack()

    @classmethod
    @contextlib.asynccontextmanager
    async def running(cls, monkeypatch):
        self = cls()
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(self._on_loop_error)
        monkeypatch.setattr(threading, 'excepthook', lambda args: self.errors.append(f'in a thread: {args.exc_value!r}'))
        monkeypatch.setattr(ExponentialBackoff, 'delay', lambda _: self._pause())
        monkeypatch.setattr(random, 'uniform', self._short_pause)

        init = aiohttp.ClientSession.__init__

        def remember(session, *args, **kwargs):
            init(session, *args, **kwargs)
            # As aiohttp's own test client does. Otherwise aiohttp repeats a failed request once by itself
            session._retry_connection = False
            self.http_sessions.append(session)

        monkeypatch.setattr(aiohttp.ClientSession, '__init__', remember)
        logger, handler = logging.getLogger('discord'), Errors(self.errors)
        logger.addHandler(handler)
        try:
            with http.Rest(gateways=[self.gateway]) as self.rest, self._serving:
                async with http.server(self.rest), self.server:
                    try:
                        yield self
                    finally:
                        left = await self._clean_up()
                    assert not self.errors, 'errors in the background:\n' + '\n'.join(self.errors)
                    assert not left, f'left behind after closing: {left}'
        finally:
            logger.removeHandler(handler)
            loop.set_exception_handler(None)

    # Clients

    def client(self, cls=Client, **options):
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
        """Start a client and wait until it is ready. Returns the task of start(), and the connection."""
        count = len(self.server.wires)
        task = self.start(client, **options)
        await self.ready(client, task)
        return task, self.server.wires[count]

    async def ready(self, client, task):
        await until(lambda: client.is_ready() or task.done(), 'the client to be ready')
        if task.done():
            task.result()
        assert client.is_ready(), 'start() returned before the client was ready'

    async def connection(self, number, *, logged_in=False):
        """Wait for the connection with this number, starting at 1, and perhaps until the client has logged in there."""
        wires = self.server.wires
        await until(lambda: len(wires) >= number, f'connection {number}, there was {self.history}')
        wire = wires[number - 1]
        if logged_in:
            await until(lambda: login(wire) is not None or wire.closed, f'a login on connection {number}')
            assert login(wire) is not None, f'connection {number} was closed without a login'
        return wire

    def gate(self):
        self._gates.append(Gate())
        return self._gates[-1]

    # What is there

    @property
    def history(self):
        """The path of each attempt to connect, 'pause' for each backoff, and 'short pause' after a refusal."""
        return [yarl.URL(step).path for step in self.server.history]

    @property
    def live(self):
        """The connections that are open and logged in."""
        return [wire for wire in self.server.wires if not wire.closed and login(wire) is not None]

    @property
    def threads(self):
        """The threads that were started since the test began, for example for heartbeats."""
        return [thread for thread in threading.enumerate() if thread not in self._threads]

    def _pause(self):
        self.server.history.append('pause')
        return self.delay

    def _short_pause(self, shortest, longest):
        assert 0 < shortest < longest <= 5
        self.server.history.append('short pause')
        return self.delay

    # Cleaning up

    def _on_loop_error(self, loop, context):
        self.errors.append(f'in the event loop: {context["message"]}: {context.get("exception")!r}')

    def _tasks(self):
        # Each open socket has a task at the server's end. On Windows a listening server has one too, which doesn't count
        tasks = asyncio.all_tasks() - {asyncio.current_task()}
        return [task for task in tasks if getattr(task.get_coro(), '__name__', None) != 'accept_coro']

    def _left(self):
        return [*self._tasks(), *self.threads, *(session for session in self.http_sessions if not session.closed)]

    def _cancel_tasks(self):
        for task in self._tasks():
            task.cancel()
        return self._tasks()

    async def _clean_up(self):
        """Close the clients as a user would. Returns what is left after that, and ends it by force."""
        for gate in self._gates:
            gate.open()
        closing = [asyncio.create_task(client.close()) for client in self._clients if not client.is_closed()]
        with contextlib.suppress(AssertionError):
            await until(lambda: not self._left())
        left = [repr(thing) for thing in self._left()]

        if left:
            for thread in self.threads:
                getattr(thread, 'stop', lambda: None)()
            for wire in self.server.wires:
                await wire.abort()
            with contextlib.suppress(AssertionError):
                # Shard.reidentify can swallow a cancellation, so one may not be enough
                await until(lambda: not self._cancel_tasks())
            for session in self.http_sessions:
                await session.close()

        # A failed task that nobody asked for its result reports the error when it is deleted
        closing.clear()
        self._starts.clear()
        gc.collect()
        await asyncio.sleep(0)
        return left


@pytest_asyncio.fixture
async def world(monkeypatch):
    async with World.running(monkeypatch) as world:
        yield world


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
        await super().before_identify_hook(shard_id, initial=initial)
        await self._pause('before_identify_hook')


def held_client(world, hook, cls=HeldClient):
    """A client that is held in a hook, and the gate that holds it."""
    gate = world.gate()
    return world.client(lambda **options: cls(hook, gate, **options)), gate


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
    """Await run() the next time the client closes, before its connection is closed."""
    tree = client._connection._command_tree or app_commands.CommandTree(client)
    await tree.set_translator(Cleanup(run))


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


@pytest.mark.parametrize(
    'answer', [{'refuse': 0}, {'refuse': 404}, {'first': 4000}, {'login': 4000}], ids=['hangs-up', '404', 'drops', 'refuses']
)
@pytest.mark.asyncio
async def test_dead_resume_url_falls_back_to_the_default_gateway(world, answer):
    client = world.client()
    task, first = await world.connected(client)

    world.server.hosts[RESUME_HOST] = Plan(**answer)
    await send(first, RECONNECT)

    await until(lambda: len(world.history) >= 4)
    assert world.history[:4] == [DEFAULT, RESUME_HOST, 'pause', DEFAULT]
    await until(lambda: world.live)
    # Still the old session, because only the host is gone
    assert world.live[0].conn.data(RESUME)[0]['session_id'] == '1'
    await closed(client, task)


@pytest.mark.asyncio
async def test_silent_resume_url_falls_back_to_the_default_gateway(world):
    client = world.client()
    task, first = await world.connected(client)

    world.server.hosts[RESUME_HOST] = Plan(first=None)
    await send(first, RECONNECT)
    await (await world.connection(2)).seen()
    clock.skip(61)

    await until(lambda: world.live or len(world.history) > 4)
    assert world.history == [DEFAULT, RESUME_HOST, 'pause', DEFAULT]
    await closed(client, task)


# ResumeUrlForgotten: a session that was resumed at the default gateway never goes back to its resume URL


async def held(client):
    """The connection has held for long enough to count as one that worked."""
    await until(lambda: client.ws.open and client.ws._login_time is not None, 'the answer to the login')
    client.ws._login_time -= 100


async def reconnected(connection, world):
    """Discord asks the client to reconnect once its login has been answered. Returns the next connection."""
    await until(lambda: connection.conn.session is not None, 'the answer to the login')
    number = len(world.server.wires) + 1
    await send(connection, RECONNECT)
    return await world.connection(number, logged_in=True)


@pytest.mark.asyncio
async def test_session_keeps_its_resume_url_after_an_outage(world):
    client = world.client()
    task, first = await world.connected(client)

    world.server.hosts = {DEFAULT: Plan(refuse=503), RESUME_HOST: Plan(refuse=503)}
    await first.abort()
    await until(lambda: world.history.count('pause') >= 3, 'three failed attempts')
    world.server.hosts.clear()
    connection = await world.connection(2, logged_in=True)
    assert (path(connection), login(connection)) == (DEFAULT, RESUME)

    for _ in range(3):
        connection = await reconnected(connection, world)
        assert (path(connection), login(connection)) == (RESUME_HOST, RESUME)
    assert len(world.gateway.sessions) == 1
    await closed(client, task)


@pytest.mark.asyncio
async def test_session_keeps_its_resume_url_after_a_fallback_was_dropped(world):
    client = world.client()
    task, first = await world.connected(client)
    # The resume URL answers 503, and the new session that the client then asks for doesn't start
    world.server.plans.extend([Plan(refuse=503), Plan(login=4000)])
    await send(first, RECONNECT)
    third = await world.connection(3, logged_in=True)
    assert login(third) == RESUME

    fourth = await reconnected(third, world)
    assert (path(fourth), login(fourth)) == (RESUME_HOST, RESUME)
    await closed(client, task)


@pytest.mark.asyncio
async def test_dead_resume_url_costs_one_attempt_per_reconnect(world):
    client = world.client()
    task, connection = await world.connected(client)
    world.server.hosts[RESUME_HOST] = Plan(refuse=0)
    world.server.history.clear()
    for _ in range(3):
        await held(client)
        connection = await reconnected(connection, world)
        assert login(connection) == RESUME
    assert world.history == [RESUME_HOST, 'pause', DEFAULT] * 3
    await closed(client, task)


# BareFallbackUrl: the fallback after a 5xx doesn't ask for the version, encoding and compression that the client decodes


@pytest.mark.asyncio
async def test_fallback_after_a_5xx_asks_for_the_same_format(world):
    client = world.client()
    task, first = await world.connected(client)

    world.server.hosts[RESUME_HOST] = Plan(refuse=503)
    await send(first, RECONNECT)

    second = await world.connection(2, logged_in=True)
    assert path(second) == DEFAULT
    queries = [yarl.URL(step).query for step in world.server.history]
    assert queries[0].keys() == {'v', 'encoding', 'compress'}
    assert queries == [queries[0]] * 3
    await closed(client, task)


# BackoffIgnoresClose: connect() keeps sleeping after close(), for up to 1024 s


@pytest.mark.parametrize('answer', [{'refuse': 0}, {'first': 4000}], ids=['refused', 'dropped'])
@pytest.mark.asyncio
async def test_close_ends_the_pause_between_attempts(world, answer):
    world.delay = 1000.0
    world.server.hosts[DEFAULT] = Plan(**answer)
    client = world.client()
    task = world.start(client)
    await until(lambda: 'pause' in world.history, 'a pause')
    await settle()

    await closed(client, task)
    assert world.history == [DEFAULT, 'pause']


@pytest.mark.asyncio
async def test_close_ends_the_pause_after_clear(world):
    world.delay = 1000.0
    world.server.hosts[DEFAULT] = Plan(refuse=0)
    client = world.client()
    task = world.start(client)
    await until(lambda: 'pause' in world.history, 'a pause')
    await settle()

    client.clear()  # the client is open, so the pause still belongs to it
    await closed(client, task)


@pytest.mark.asyncio
async def test_cancelled_pause_is_forgotten(world):
    world.delay = 1000.0
    world.server.hosts[DEFAULT] = Plan(refuse=0)
    client = world.client()
    task = world.start(client)
    for number in (1, 2, 3):
        await until(lambda: world.history.count('pause') == number, 'a pause')
        await settle()
        assert len(client._closing._waiters) == 1
        task.cancel()
        await until(task.done, 'start() or connect() to end')
        assert task.cancelled()
        assert not client._closing._waiters
        # The client is still open, so it can connect again
        task = asyncio.create_task(client.connect())
    await until(lambda: world.history.count('pause') == 4, 'a pause')
    await closed(client, task)


@pytest.mark.asyncio
async def test_close_ends_the_pause_after_a_refused_session(world):
    world.delay = 1000.0
    client = world.client()
    task, first = await world.connected(client)
    world.gateway.sessions['1'].alive = False
    await send(first, RECONNECT)
    await until(lambda: 'short pause' in world.history, 'a pause')
    await settle()

    await closed(client, task)
    assert world.history == [DEFAULT, RESUME_HOST, 'short pause']


# CancelledClose: cancelling one caller of close() cancels the closing itself


@pytest.mark.parametrize('cancelled', [0, 1], ids=['the first', 'a later one'])
@pytest.mark.asyncio
async def test_closing_goes_on_when_a_caller_is_cancelled(world, cancelled):
    client, gate = world.client(), world.gate()
    await clean_up_with(client, gate)
    task, connection = await world.connected(client)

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
    await until(lambda: connection.closed, 'the connection to close')
    await close(client)


@pytest.mark.parametrize('cls', [Client, ShardedClient])
@pytest.mark.asyncio
async def test_closing_goes_on_when_async_with_is_cancelled(world, cls):
    client, gate = world.client(cls, shard_count=1), world.gate()
    await clean_up_with(client, gate)
    leave = asyncio.Event()

    async def use():
        async with client:
            await leave.wait()

    using = asyncio.create_task(use())
    await settle()
    task, connection = await world.connected(client)
    closing = asyncio.create_task(client.close())
    await gate.reached()
    leave.set()
    await settle()
    using.cancel()
    await until(using.done, 'the cancelled `async with` to end')
    gate.open()

    await ended(closing, 'close()')
    await ended(task, 'start() to return')
    await until(lambda: connection.closed, 'the connection to close')


# ClosingNeverRan: close() is cancelled before its task has run, and then every later close() only raises CancelledError


async def cancelled_close(client):
    """close(), and everything that it started is cancelled at once, as at the end of asyncio.run()."""
    closing = asyncio.create_task(client.close())
    await asyncio.sleep(0)
    client._closing_task.cancel()
    while not client._closing_task.cancelled():
        await asyncio.sleep(0)
    return closing


def close_again(client, how):
    return client.close() if how == 'close()' else client.__aexit__(None, None, None)


@pytest.mark.parametrize('how', ['close()', 'async with'])
@pytest.mark.parametrize('cls', [Client, ShardedClient])
@pytest.mark.asyncio
async def test_closing_that_never_ran_can_be_repeated(world, cls, how):
    client, cleanups = world.client(cls, shard_count=1), []

    async def clean_up():
        cleanups.append(client.is_closed())

    await clean_up_with(client, clean_up)
    task, connection = await world.connected(client)
    closing = await cancelled_close(client)
    with pytest.raises(asyncio.CancelledError):
        await closing
    assert client.is_closed() and cleanups == [] and not connection.closed

    await ended(asyncio.create_task(close_again(client, how)), 'the second close()')
    await ended(task, 'start() to return')
    await until(lambda: connection.closed, 'the connection to close')
    assert cleanups == [True]
    assert all(session.closed for session in world.http_sessions)
    await close(client)
    assert cleanups == [True]


@pytest.mark.parametrize('how', ['close()', 'async with'])
@pytest.mark.parametrize('cls', [Client, ShardedClient])
@pytest.mark.asyncio
async def test_close_in_the_same_turn_as_the_cancellation(world, cls, how):
    client, cleanups = world.client(cls, shard_count=1), []

    async def clean_up():
        cleanups.append(client.is_closed())

    await clean_up_with(client, clean_up)
    task, connection = await world.connected(client)
    closing = asyncio.create_task(client.close())
    await asyncio.sleep(0)
    client._closing_task.cancel()
    await close_again(client, how)  # The cancelled task hasn't had its turn yet

    assert cleanups == [True]
    with pytest.raises(asyncio.CancelledError):
        await closing
    await ended(task, 'start() to return')
    await until(lambda: connection.closed, 'the connection to close')


@pytest.mark.parametrize('how', ['close()', 'async with'])
@pytest.mark.parametrize('cls', [Client, ShardedClient])
@pytest.mark.asyncio
async def test_calls_that_wait_for_a_cancelled_closing_close_the_client(world, cls, how):
    client, gate = world.client(cls, shard_count=1), world.gate()
    await clean_up_with(client, gate)
    task, connection = await world.connected(client)
    closing = asyncio.create_task(client.close())
    await gate.reached()
    closings, http_close, http_gate = [], client.http.close, asyncio.Event()

    async def counted():
        closings.append(client._closing_task)
        if len(closings) == 2:
            await http_gate.wait()
        await http_close()

    client.http.close = counted
    first, waiting = client._closing_task, [asyncio.create_task(close_again(client, how)) for _ in range(3)]
    await settle()
    first.cancel()
    await settle()
    assert len(closings) == 2 and not any(call.done() for call in waiting)  # All wait for the second closing
    http_gate.set()
    for call in waiting:
        await ended(call, 'a call that waited')
    assert closings == [first, client._closing_task] and first is not client._closing_task
    with pytest.raises(asyncio.CancelledError):
        await closing
    await ended(task, 'start() to return')
    await until(lambda: connection.closed, 'the connection to close')


@pytest.mark.parametrize('everything', [False, True], ids=['the call', 'the call and the closing'])
@pytest.mark.parametrize('how', ['close()', 'async with'])
@pytest.mark.parametrize('cls', [Client, ShardedClient])
@pytest.mark.asyncio
async def test_call_that_waits_for_the_closing_can_be_cancelled(world, cls, how, everything):
    client, gate = world.client(cls, shard_count=1), world.gate()
    await clean_up_with(client, gate)
    task, _ = await world.connected(client)
    closing = asyncio.create_task(client.close())
    await gate.reached()
    first, waiting = client._closing_task, asyncio.create_task(close_again(client, how))
    await settle()
    if everything:
        first.cancel()
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    await settle()
    assert client._closing_task is first and first.cancelled() == everything
    gate.open()
    await asyncio.gather(closing, return_exceptions=True)
    await close(client)
    await ended(task, 'start() to return')


@pytest.mark.parametrize('cls', [Client, ShardedClient])
@pytest.mark.asyncio
async def test_call_that_waited_does_not_close_the_next_opening(world, cls):
    client, gate = world.client(cls, shard_count=1), world.gate()
    await clean_up_with(client, gate)
    task, _ = await world.connected(client)

    async def close_and_clear():
        try:
            await client.close()
        finally:
            client.clear()

    clearing = asyncio.create_task(close_and_clear())
    await gate.reached()
    waiting = asyncio.create_task(client.close())
    await settle()
    client._closing_task.cancel()
    await ended(waiting, 'the call that waited')
    await asyncio.gather(clearing, return_exceptions=True)
    assert not client.is_closed()
    await ended(task, 'start() to return')


@pytest.mark.parametrize('error', [None, ValueError('unload')], ids=['returned', 'raised'])
@pytest.mark.parametrize('cls', [Client, ShardedClient])
@pytest.mark.asyncio
async def test_closing_that_ended_by_itself_is_not_repeated(world, cls, error):
    client, closes = world.client(cls, shard_count=1), []
    http_close = client.http.close

    async def counted():
        closes.append(1)
        await http_close()

    async def clean_up():
        if error:
            raise error

    client.http.close = counted
    await clean_up_with(client, clean_up)
    task, _ = await world.connected(client)
    for _ in range(3):
        (result,) = await asyncio.gather(client.close(), return_exceptions=True)
        assert result is error
    assert closes == [1]
    await ended(task, 'start() to return')


@pytest.mark.parametrize('cls', [Client, ShardedClient])
@pytest.mark.asyncio
async def test_closing_that_was_cut_short_can_be_repeated(world, cls):
    client, gate = world.client(cls, shard_count=1), world.gate()
    await clean_up_with(client, gate)
    task, connection = await world.connected(client)
    closing = asyncio.create_task(client.close())
    await gate.reached()
    client._closing_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing

    await close(client)
    await ended(task, 'start() to return')
    await until(lambda: connection.closed, 'the connection to close')


@pytest.mark.asyncio
async def test_closing_that_was_cut_short_leaves_the_rest_to_the_next_one(world):
    client, gate, disconnected = world.client(), world.gate(), []
    task, _ = await world.connected(client)

    class Voice(discord.VoiceProtocol):
        async def disconnect(self, *, force):
            await gate()
            disconnected.append(self.channel)
            self.client._connection._remove_voice_client(self.channel)

    for guild_id in (1, 2):
        client._connection._add_voice_client(guild_id, Voice(client, guild_id))
    closing = asyncio.create_task(client.close())
    await gate.reached()
    client._closing_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    assert disconnected == []

    gate.open()
    await close(client)
    assert disconnected == [1, 2]
    await ended(task, 'start() to return')


@pytest.mark.asyncio
async def test_closing_that_never_ran_is_repeated_during_a_pause(world):
    world.delay = 1000.0
    world.server.hosts[DEFAULT] = Plan(refuse=0)
    client = world.client()
    task = world.start(client)
    await until(lambda: 'pause' in world.history, 'a pause')
    await settle()

    closing = await cancelled_close(client)
    await client.close()  # connect() is still on its way out of the pause
    await asyncio.gather(closing, return_exceptions=True)
    await ended(task, 'start() to return')


@pytest.mark.parametrize('cls', [Client, ShardedClient])
def test_closing_that_never_ran_can_be_repeated_in_a_second_event_loop(cls):
    client, translator = cls(intents=discord.Intents.none()), Cleanup(lambda: None)
    unloads = []

    async def unload():
        unloads.append(asyncio.get_running_loop())

    translator.unload = unload

    async def leave():
        await client._async_setup_hook()
        await app_commands.CommandTree(client).set_translator(translator)
        asyncio.create_task(client.close())  # asyncio.run() cancels it in its first turn

    asyncio.run(leave())
    assert client.is_closed() and unloads == []
    asyncio.run(client.close())
    assert len(unloads) == 1


class Leaves(discord.VoiceProtocol):
    """Its disconnect() is a cleanup of close(), and can do what a bot's own cleanup can."""

    def __init__(self, client, number, work):
        super().__init__(client, number)
        self.work = work

    async def disconnect(self, *, force):
        try:
            await self.work()
        finally:
            self.client._connection._remove_voice_client(self.channel)


async def events_arrive(client, seen):
    """Waits for an event, and dispatches one that has a handler."""

    async def on_cleanup():
        seen.append((asyncio.get_running_loop(), 'handler'))

    client.event(on_cleanup)
    waiting = asyncio.ensure_future(client.wait_for('cleanup', timeout=LIMIT))
    await asyncio.sleep(0)
    client.dispatch('cleanup')
    await waiting
    await asyncio.sleep(0)
    seen.append((asyncio.get_running_loop(), 'waiter'))


@pytest.mark.parametrize('cls', [Client, ShardedClient])
@pytest.mark.asyncio
async def test_cleanup_of_a_repeated_closing_gets_events(cls):
    client, gate, seen = cls(intents=discord.Intents.none()), asyncio.Event(), []
    await client._async_setup_hook()
    client._connection._add_voice_client(1, Leaves(client, 1, gate.wait))
    client._connection._add_voice_client(2, Leaves(client, 2, lambda: events_arrive(client, seen)))
    closing = asyncio.create_task(client.close())
    await settle()
    client._closing_task.cancel()
    await asyncio.gather(closing, return_exceptions=True)
    assert seen == []  # The first closing took the loop away, and has left this cleanup to the next one

    await close(client)
    loop = asyncio.get_running_loop()
    assert seen == [(loop, 'handler'), (loop, 'waiter')]


EAGER = pytest.param(True, marks=pytest.mark.skipif(sys.version_info < (3, 12), reason='asyncio has no eager tasks'))


@pytest.mark.parametrize('eager', [False, EAGER], ids=['lazy', 'eager'])
@pytest.mark.parametrize('was_ready', [False, True], ids=['not ready', 'ready'])
@pytest.mark.parametrize('first', ['never ran', 'not called'])
@pytest.mark.parametrize('cls', [Client, ShardedClient])
def test_cleanup_of_a_closing_in_a_second_event_loop_gets_events(cls, first, was_ready, eager):
    client, seen, loops = cls(intents=discord.Intents.none()), [], []

    async def leave():
        await client._async_setup_hook()
        ready = asyncio.create_task(client.wait_until_ready())
        await settle()
        if was_ready:
            client._ready.set()
            await ready
        if first == 'never ran':
            asyncio.create_task(client.close())  # asyncio.run() cancels it in its first turn

    async def clean_up():
        # With eager tasks this runs before close() has made its task
        await events_arrive(client, seen)
        ready = asyncio.ensure_future(client.wait_until_ready())
        await settle()
        seen.append(ready.done())  # A client stays ready until it is closed
        ready.cancel()

    async def come_back():
        loops.append(asyncio.get_running_loop())
        if eager:
            loops[0].set_task_factory(asyncio.eager_task_factory)
        await client.close()
        loops[0].set_task_factory(None)
        client.clear()
        # What login() does. Then the client is as new, also if it was never in this loop before
        await client._async_setup_hook()
        assert not client.is_ready()
        ready = asyncio.create_task(client.wait_until_ready())
        await settle()
        assert not ready.done()
        client._ready.set()
        await ready
        await client.close()

    asyncio.run(leave())
    client._connection._add_voice_client(1, Leaves(client, 1, clean_up))
    asyncio.run(come_back())
    assert seen == [(loops[0], 'handler'), (loops[0], 'waiter'), was_ready]


@pytest.mark.parametrize('cls', [Client, ShardedClient])
@pytest.mark.asyncio
async def test_closing_leaves_a_client_to_the_event_loop_that_still_runs_it(cls):
    client, loop = cls(intents=discord.Intents.none()), asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever)
    thread.start()
    try:
        asyncio.run_coroutine_threadsafe(client._async_setup_hook(), loop).result(LIMIT)
        await client.close()
        assert client._connection.loop is loop
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(LIMIT)
        loop.close()


@pytest.mark.parametrize('first', ['never ran', 'not called'])
@pytest.mark.parametrize('cls', [Client, ShardedClient])
def test_closing_leaves_a_client_to_an_event_loop_that_is_paused(cls, first):
    client, paused = cls(intents=discord.Intents.none()), asyncio.new_event_loop()

    async def leave():
        await client._async_setup_hook()
        waiting = asyncio.create_task(client.wait_until_ready())
        await settle()
        if first == 'never ran':
            closing = await cancelled_close(client)
            await asyncio.gather(closing, return_exceptions=True)
        return waiting

    async def come_back(waiting):
        await client._async_setup_hook()  # What login() does
        client._handle_ready()
        await asyncio.wait_for(waiting, LIMIT)

    try:
        waiting = paused.run_until_complete(leave())
        asyncio.run(client.close())
        assert client._connection.loop is paused
        client.clear()
        paused.run_until_complete(come_back(waiting))
        paused.run_until_complete(client.close())
    finally:
        paused.close()


# NoSocketYet: connect() dies of an AttributeError if the very first connection ends before HELLO


@pytest.mark.asyncio
async def test_first_connection_dropped_before_hello(world):
    world.server.plans.append(Plan(first=4000))
    client = world.client()
    task, _ = await world.connected(client)

    assert login(world.live[0]) == IDENTIFY
    await closed(client, task)


@pytest.mark.asyncio
async def test_close_while_waiting_for_the_first_hello(world):
    world.server.hosts[DEFAULT] = Plan(first=None)
    client = world.client()
    task = world.start(client)
    await (await world.connection(1)).seen()

    await closed(client, task)
    assert world.history == [DEFAULT]


# NoBackoff: the client reconnects with no pause if Discord accepts connections but drops each one


def steps(world):
    """What the client did, without the addresses that it dialled."""
    return [step if 'pause' in step else 'attempt' for step in world.history]


@pytest.mark.parametrize(
    'answer', [{'first': 4000}, {'login': 4000}, {'login': INVALID_SESSION}], ids=['drops', 'refuses', 'invalidates']
)
@pytest.mark.asyncio
async def test_pause_after_each_attempt_that_did_not_log_in(world, answer, caplog):
    caplog.set_level('INFO', logger='discord.client')
    client = world.client()
    task, first = await world.connected(client)

    world.server.plans.extend(Plan(**answer) for _ in range(3))
    world.server.history.clear()
    await send(first, RECONNECT)

    await until(lambda: steps(world).count('attempt') >= 4, 'four attempts')
    # If Discord refuses the RESUME, a new session can follow soon
    first_pause = 'short pause' if answer == {'login': INVALID_SESSION} else 'pause'
    assert steps(world) == ['attempt', first_pause, 'attempt', 'pause', 'attempt', 'pause', 'attempt']
    assert sum(message.startswith('Attempting a reconnect in') for message in caplog.messages) == 3
    await until(lambda: world.live)
    await closed(client, task)


async def refused_after_an_outage(world, plan):
    """The client is back after a long outage, and Discord doesn't resume its session."""
    client = world.client()
    task, first = await world.connected(client)

    world.server.hosts = {DEFAULT: Plan(refuse=503), RESUME_HOST: Plan(refuse=503)}
    await first.abort()
    # The outage ends between two attempts, not between the two addresses that one of them tries
    await until(lambda: world.history.count('pause') >= 6 and world.history[-1] == 'pause', 'failed attempts')
    world.gateway.sessions['1'].alive = False
    world.server.plans.append(plan)
    world.server.hosts.clear()

    await until(lambda: len(world.gateway.sessions) == 2, 'a new session')
    assert [login(wire) for wire in world.server.wires] == [IDENTIFY, RESUME, IDENTIFY]
    assert steps(world)[-4:] == ['pause', 'attempt', 'short pause', 'attempt']
    await until(lambda: world.live)
    await closed(client, task)


@pytest.mark.asyncio
async def test_refused_session_does_not_add_to_the_pauses_of_an_outage(world):
    await refused_after_an_outage(world, Plan())


@pytest.mark.parametrize('errno', [54, 10054])
@pytest.mark.asyncio
async def test_pause_when_the_network_resets_each_attempt(world, errno):
    connector = FlakyConnector()
    client = world.client(connector=connector)
    task, first = await world.connected(client)

    world.server.history.clear()
    connector.failures = [aiohttp.ClientOSError(errno, 'Connection reset by peer') for _ in range(3)]
    await send(first, RECONNECT)

    second = await world.connection(2, logged_in=True)
    assert steps(world) == ['pause', 'pause', 'pause', 'attempt']
    assert login(second) == RESUME
    await closed(client, task)


@pytest.mark.parametrize('during', ['connecting', 'login'])
@pytest.mark.asyncio
async def test_first_connection_is_tried_again(world, monkeypatch, during):
    connector = FlakyConnector()
    client = world.client(connector=connector)
    if during == 'connecting':
        connector.failures = [aiohttp.ClientError('no route')]
    else:
        fail_next_send(monkeypatch, ConnectionResetError(10054, 'reset'))
    task = world.start(client)
    await until(lambda: world.live)
    assert steps(world) == (['pause', 'attempt'] if during == 'connecting' else ['attempt', 'pause', 'attempt'])
    assert login(world.live[0]) == IDENTIFY
    await closed(client, task)


# ResumeWithoutSession: the client sends RESUME with a session ID of null


@pytest.mark.parametrize('cls', [Client, ShardedClient])
@pytest.mark.asyncio
async def test_identify_if_the_connection_is_lost_before_ready(world, cls):
    world.server.plans.extend([Plan(login=4000), Plan(login=4000)])
    client = world.client(cls, shard_count=1)
    task, _ = await world.connected(client)

    assert [login(wire) for wire in world.server.wires] == [IDENTIFY] * 3
    await closed(client, task)


@pytest.mark.parametrize('cls', [Client, ShardedClient])
@pytest.mark.parametrize('answer', [{'refuse': 0}, {'first': 4000}], ids=['hangs-up', 'drops'])
@pytest.mark.asyncio
async def test_identify_if_the_first_attempt_after_invalid_session_fails(world, answer, cls):
    client = world.client(cls, shard_count=1)
    task, first = await world.connected(client)

    world.server.plans.extend([Plan(login=INVALID_SESSION), Plan(**answer)])
    await send(first, RECONNECT)

    await until(lambda: len(world.gateway.sessions) == 2, 'a new session')
    logins = [login(wire) for wire in world.server.wires]
    assert [op for op in logins if op is not None] == [IDENTIFY, RESUME, IDENTIFY]
    await closed(client, task)


# RefusedSessionLoop: the client repeats the RESUME that Discord rejects with 4007 or 4009


@pytest.mark.parametrize('cls', [Client, ShardedClient])
@pytest.mark.parametrize('code', [4007, 4009])
@pytest.mark.asyncio
async def test_new_session_after_discord_rejects_the_old_one(world, code, cls):
    client = world.client(cls, shard_count=1)
    task, first = await world.connected(client)

    world.server.hosts[RESUME_HOST] = Plan(login=code)
    await hang_up(first, 4000)

    second, third = await world.connection(2, logged_in=True), await world.connection(3, logged_in=True)
    assert (path(second), login(second)) == (RESUME_HOST, RESUME)
    assert (path(third), login(third)) == (DEFAULT, IDENTIFY)
    await until(lambda: len(world.gateway.sessions) == 2, 'a new session')
    await closed(client, task)


@pytest.mark.parametrize('code', [4007, 4009])
@pytest.mark.asyncio
async def test_rejected_session_is_not_tried_again_later(world, code):
    client = world.client()
    task, first = await world.connected(client)

    world.server.plans.append(Plan(login=4000))
    await hang_up(first, code)

    await world.connection(3, logged_in=True)
    assert [login(wire) for wire in world.server.wires] == [IDENTIFY] * 3
    assert world.history == [DEFAULT, DEFAULT, 'pause', DEFAULT]
    await closed(client, task)


@pytest.mark.asyncio
async def test_rejected_session_does_not_add_to_the_pauses_of_an_outage(world):
    await refused_after_an_outage(world, Plan(login=4009))


@pytest.mark.asyncio
async def test_rejected_session_of_a_shard_leaves_its_resume_url(world):
    client = world.client(ShardedClient, shard_count=1)
    task, first = await world.connected(client)

    world.server.plans.append(Plan(first=4000))
    await hang_up(first, 4009)

    await world.connection(3, logged_in=True)
    assert world.history == [DEFAULT, DEFAULT, 'pause', DEFAULT]
    await until(lambda: len(world.gateway.sessions) == 2, 'a new session')
    await closed(client, task)


# DispatchAfterClose: connect() dies of an AttributeError if it dispatches an event after close()


@pytest.mark.asyncio
async def test_disconnect_event_after_close(world):
    class Listening(HeldClient):
        seen = 0

        async def on_disconnect(self):
            self.seen += 1

    client, gate = held_client(world, 'before_identify_hook', Listening)
    task = world.start(client)
    await gate.reached()
    await close(client)
    gate.open()

    await ended(task, 'start() to return')
    await until(lambda: client.seen == 1, 'on_disconnect')


# CloseCodeLost: Discord receives 4000 instead of 1000, so the session stays alive and the bot can look online


@pytest.mark.asyncio
async def test_close_ends_the_session_at_discord(world):
    client = world.client()
    task, connection = await world.connected(client)
    await settle()

    await closed(client, task)
    await until(lambda: connection.closed, 'the connection to close')
    assert connection.conn.client_code == 1000
    assert not world.gateway.sessions['1'].alive


# HeartbeatReplyQueued: the client waits for the limit on sending before it answers a heartbeat request, and reads nothing


async def reach_the_limit(client):
    for _ in range(200):
        if client.is_ws_ratelimited():
            return
        await client.ws.voice_state(1, None)  # The bot isn't in this guild, so nothing happens
    raise AssertionError('200 messages, and the client is not rate limited')


@pytest.mark.asyncio
async def test_heartbeat_request_is_answered_while_ratelimited(world):
    client = world.client()
    task, connection = await world.connected(client)
    await reach_the_limit(client)

    before = heartbeats(connection)
    await send(connection, HEARTBEAT)
    await until(lambda: heartbeats(connection) > before, 'the heartbeat')
    await closed(client, task)


@pytest.mark.parametrize('ratelimited', [False, True])
@pytest.mark.asyncio
async def test_answer_to_a_heartbeat_request_is_a_debug_event(world, ratelimited):
    class Listening(Client):
        sent = []

        async def on_socket_raw_send(self, payload):
            self.sent.append(json.loads(payload))

    client = world.client(Listening, enable_debug_events=True)
    task, connection = await world.connected(client)
    if ratelimited:
        await reach_the_limit(client)
    await settle()
    client.sent.clear()

    before = heartbeats(connection)
    await send(connection, HEARTBEAT)
    await until(lambda: heartbeats(connection) > before, 'the heartbeat')
    await settle()
    assert client.sent == [connection.conn.received[-1]]
    await closed(client, task)


# OrphanConnection: a connection that the client gave up stays open, and its thread keeps sending heartbeats


@pytest.mark.asyncio
async def test_attempt_that_times_out_is_closed(world):
    world.delay = 1000.0
    client, gate = held_client(world, 'before_identify_hook')
    world.start(client)
    await gate.reached()
    connection = await world.connection(1)
    assert len(world.threads) == 1

    clock.skip(61)  # connect() gives an attempt 60 s

    await until(lambda: 'pause' in world.history, 'the attempt to time out')
    await until(lambda: connection.closed, 'the connection to close')
    await until(lambda: not world.threads, 'the heartbeat thread to end')


@pytest.mark.asyncio
async def test_attempt_that_is_cancelled_is_closed(world):
    client, gate = held_client(world, 'before_identify_hook')
    task = world.start(client)
    await gate.reached()
    connection = await world.connection(1)

    task.cancel()
    await until(task.done, 'start() to end')
    assert task.cancelled()
    await until(lambda: connection.closed, 'the connection to close')
    await until(lambda: not world.threads, 'the heartbeat thread to end')


@pytest.mark.asyncio
async def test_cancelled_attempt_does_not_wait_for_discord(world):
    client, gate = held_client(world, 'before_identify_hook')
    task = world.start(client)
    await gate.reached()
    connection = await world.connection(1)
    connection.pause()

    task.cancel()
    await until(task.done, 'start() to end')
    assert task.cancelled()
    await connection.abort()


@pytest.mark.asyncio
async def test_attempt_is_closed_if_its_hook_closes_the_client(world):
    class Closing(Client):
        async def before_identify_hook(self, shard_id, *, initial=False):
            await self.close()

    client = world.client(Closing)
    await ended(world.start(client), 'start() to return')
    assert client.is_closed()
    await until(lambda: not world.threads, 'the heartbeat thread to end')


def fail_next_send(monkeypatch, error):
    """Raise this error when a client sends its next message."""
    send_str = aiohttp.ClientWebSocketResponse.send_str
    failures = [error]

    async def fail_once(self, *args, **kwargs):
        if failures:
            raise failures.pop()
        return await send_str(self, *args, **kwargs)

    monkeypatch.setattr(aiohttp.ClientWebSocketResponse, 'send_str', fail_once)


@pytest.mark.asyncio
async def test_disconnect_event_does_not_wait_for_discord(world, monkeypatch):
    class Listening(Client):
        disconnects = 0

        async def on_disconnect(self):
            self.disconnects += 1

    client = world.client(Listening)
    task, connection = await world.connected(client)
    connection.pause()
    fail_next_send(monkeypatch, ConnectionResetError('the network is gone'))
    await send(connection, HEARTBEAT)

    await until(lambda: client.disconnects == 1, 'on_disconnect')
    # The client waits for the answer to its close frame now, and can be cancelled there
    assert not task.done()
    task.cancel()
    await until(task.done, 'start() to end')
    await settle()
    assert client.disconnects == 1
    await connection.abort()


@pytest.mark.parametrize('errno', [32, 10054])
@pytest.mark.asyncio
async def test_connection_is_closed_if_a_reply_fails(world, monkeypatch, errno):
    client = world.client()
    task, first = await world.connected(client)
    fail_next_send(monkeypatch, ConnectionResetError(errno, 'the network is gone'))
    await send(first, HEARTBEAT)

    second = await world.connection(2, logged_in=True)
    await until(lambda: first.closed, 'the first connection to close')
    await until(lambda: len(world.threads) == 1, 'the first heartbeat thread to end')
    # The connection had worked, so the session goes on at the resume URL. After a reset that happens at once
    assert (path(second), login(second)) == (RESUME_HOST, RESUME)
    assert world.history.count('pause') == (0 if errno == 10054 else 1)
    await closed(client, task)


# CloseStepRaises: closing stops halfway if a cleanup raises


@pytest.mark.asyncio
async def test_closing_goes_on_if_a_cleanup_raises(world):
    async def fail():
        raise ValueError('unload failed')

    client = world.client()
    await clean_up_with(client, fail)
    task, connection = await world.connected(client)

    with pytest.raises(ValueError, match='unload failed'):
        await close(client)

    await ended(task, 'start() to return')  # the error was for the caller of close()
    await until(lambda: connection.closed, 'the connection to close')
    assert connection.conn.client_code == 1000
    assert all(session.closed for session in world.http_sessions)
    assert not client.is_ready()


@pytest.mark.asyncio
async def test_closing_goes_on_if_it_is_cancelled(world, monkeypatch):
    # The network stalls while the client answers Discord. Then every task is cancelled, as at the end of asyncio.run()
    client, gate = world.client(), world.gate()
    task, connection = await world.connected(client)
    send_str = aiohttp.ClientWebSocketResponse.send_str

    async def stall(self, *args, **kwargs):
        await gate()
        return await send_str(self, *args, **kwargs)

    monkeypatch.setattr(aiohttp.ClientWebSocketResponse, 'send_str', stall)
    await send(connection, HEARTBEAT)
    await gate.reached()
    connection.pause()
    closing = asyncio.create_task(client.close())
    await settle()
    assert not closing.done()  # it waits for Discord's close frame

    client._closing_task.cancel()
    await until(closing.done, 'close() to end')
    assert closing.cancelled()
    assert all(session.closed for session in world.http_sessions)
    assert not client.is_ready()
    gate.open()
    await ended(task, 'start() to return')
    await connection.abort()


@pytest.mark.asyncio
async def test_closing_goes_on_if_the_http_session_fails_to_close(world, monkeypatch):
    client = world.client()
    task, _ = await world.connected(client)
    close_http = client.http.close

    async def fail():
        await close_http()
        raise OSError('close failed')

    monkeypatch.setattr(client.http, 'close', fail)
    with pytest.raises(OSError, match='close failed'):
        await close(client)
    assert not client.is_ready()
    await ended(task, 'start() to return')


@pytest.mark.asyncio
async def test_start_up_ends_if_a_cleanup_raises(world):
    async def fail():
        raise ValueError('unload failed')

    client = world.client(guild_ready_timeout=1000.0)
    await clean_up_with(client, fail)
    task = world.start(client)
    await until(lambda: client._connection._ready_task, 'READY')
    ready = client._connection._ready_task

    with pytest.raises(ValueError, match='unload failed'):
        await close(client)

    await until(ready.done, 'the ready task to end')
    assert not client.is_ready()
    await ended(task, 'start() to return')


# IdentifyAtResumeUrl: a new session starts at the resume URL of the old one


@pytest.mark.asyncio
async def test_new_session_starts_at_the_default_gateway(world):
    client = world.client()
    task, first = await world.connected(client)

    world.server.plans.append(Plan(login=INVALID_SESSION))
    await send(first, RECONNECT)

    second, third = await world.connection(2, logged_in=True), await world.connection(3, logged_in=True)
    assert (path(second), login(second)) == (RESUME_HOST, RESUME)
    assert (path(third), login(third)) == (DEFAULT, IDENTIFY)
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
async def test_start_after_close_and_clear(world, cls):
    client = world.client(cls, shard_count=1)
    for number in (1, 2, 3):
        task, _ = await world.connected(client)
        await closed(client, task)
        client.clear()
        assert not client.is_closed()
        assert not client.is_ready()
        assert len(world.gateway.sessions) == number


@pytest.mark.asyncio
async def test_reopening_with_the_users_own_closed_connector_says_so(world):
    client = world.client(connector=aiohttp.TCPConnector())
    task, _ = await world.connected(client)
    await closed(client, task)
    client.clear()

    with pytest.raises(RuntimeError, match='connector'):
        await ended(world.start(client))


# ReopenWithoutLoop: the heartbeat thread of a client that was reopened without `async with` dies at once


@pytest.mark.asyncio
async def test_reopened_client_sends_heartbeats(world):
    client = world.client()
    task, _ = await world.connected(client)
    await closed(client, task)
    reopen(client)

    world.gateway.interval = 20
    task, second = await world.connected(client)
    await until(lambda: heartbeats(second) >= 3, 'heartbeats')
    await closed(client, task)


@pytest.mark.asyncio
async def test_sharded_client_restarts_after_a_cancelled_start(world):
    # Closing leaves a message for connect() in the shard queue, which a cancelled connect() never takes
    client = world.client(ShardedClient, shard_count=1)
    for _ in range(2):
        task, _ = await world.connected(client)
        task.cancel()
        await until(task.done, 'start() to end')
        await close(client)
        reopen(client)

    task, connection = await world.connected(client)
    await settle()
    assert not task.done()
    assert not connection.closed
    await closed(client, task)


def test_sharded_client_in_a_second_event_loop(monkeypatch):
    client = ShardedClient(intents=discord.Intents.none(), guild_ready_timeout=0.01, shard_count=1)

    async def use():
        async with World.running(monkeypatch) as world:
            world.serve(client)
            if client.is_closed():
                reopen(client)
            async with client:
                task = world.start(client)
                await ended(asyncio.create_task(client.wait_until_ready()), 'wait_until_ready()')
                await closed(client, task)

    for _ in range(2):
        asyncio.run(use())


@pytest.mark.parametrize(('cls', 'options'), [(Client, {}), (ShardedClient, {'shard_count': 1})], ids=['client', 'sharded'])
@pytest.mark.asyncio
async def test_wait_for_between_clear_and_start(world, cls, options):
    client = world.client(cls, **options)
    task, _ = await world.connected(client)
    await closed(client, task)
    client.clear()

    waiting = asyncio.create_task(client.wait_for('song_end'))
    await settle()
    client.dispatch('song_end')
    await ended(waiting, 'wait_for()')


@pytest.mark.asyncio
async def test_wait_until_ready_from_before_close(world):
    client = world.client()
    world.server.plans.append(Plan(lose={'READY'}))
    async with client:
        task = world.start(client)
        waiting = asyncio.create_task(client.wait_until_ready())
        await world.connection(1, logged_in=True)
        await closed(client, task)
    reopen(client)
    async with client:
        task, _ = await world.connected(client)
        try:
            await ended(waiting, 'wait_until_ready()')
        finally:
            waiting.cancel()
        await closed(client, task)


# ReopenResumesOldSession: the reopened client resumes the session from before, so it never becomes ready


@pytest.mark.asyncio
async def test_reopened_client_starts_a_new_session(world):
    client = world.client()
    async with client:
        task, _ = await world.connected(client)
        await closed(client, task)
    reopen(client)
    world.gateway.sessions['1'].alive = True  # Discord hasn't noticed the end of the old session yet

    world.server.plans.append(Plan(refuse=0))
    async with client:
        task = world.start(client)
        second = await world.connection(2, logged_in=True)
        assert login(second) == IDENTIFY
        await world.ready(client, task)
        await closed(client, task)


# OldLoopSurvivesClear: two connect() loops run for one client


@contextlib.asynccontextmanager
async def reopened_while_held(world, hook, *, cls=HeldClient, reconnect=True):
    """close(), clear() and start() while the first start() is in a hook. Then let the hook go on.

    Gives the client, the old start() and the new one.
    """
    client, gate = held_client(world, hook, cls)
    async with client:
        old = world.start(client, reconnect=reconnect)
        await gate.reached()
        await close(client)
    reopen(client)
    async with client:
        new = world.start(client, reconnect=reconnect)
        await world.ready(client, new)
        gate.open()
        yield client, old, new
        await closed(client, new)


@pytest.mark.parametrize('answer', [{'refuse': 0}, {'first': None}], ids=['in a pause', 'waiting for HELLO'])
@pytest.mark.asyncio
async def test_clear_before_the_old_connect_notices(world, answer):
    world.delay = 1000.0
    world.server.plans.append(Plan(**answer))
    connector = aiohttp.TCPConnector(limit=0)
    client = world.client(connector=connector)
    old = world.start(client)
    if 'refuse' in answer:
        await until(lambda: 'pause' in world.history, 'a pause')
        await connector.close()  # so that there is nothing left to wait for in close()
    else:
        # Before Python 3.12, wait_for() runs the attempt in a task of its own, so connect() hears of its end later
        await (await world.connection(1)).seen()
    await settle()
    closing = asyncio.create_task(client.close())
    await asyncio.sleep(0)
    await clear_at_once(client)
    assert not old.done()
    client.http.connector = aiohttp.TCPConnector(limit=0)

    new, _ = await world.connected(client)
    await ended(closing, 'close()')
    await ended(old, 'the old start() to end')
    assert [step for step in world.history if step != 'pause'] == [DEFAULT, DEFAULT]
    assert len(world.live) == 1
    await closed(client, new)


@pytest.mark.asyncio
async def test_old_connect_does_not_wait_for_the_next_closing(world):
    world.delay = 1000.0
    world.server.hosts[DEFAULT] = Plan(refuse=0)
    connector = aiohttp.TCPConnector(limit=0)
    client, gate = world.client(connector=connector), world.gate()
    old = world.start(client)
    await until(lambda: 'pause' in world.history, 'a pause')
    await connector.close()  # so that there is nothing left to wait for in close()
    await settle()
    first = asyncio.create_task(client.close())
    await asyncio.sleep(0)

    async def clear_and_close():
        await clear_at_once(client)
        await clean_up_with(client, gate)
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
async def test_login_from_before_clear_ends(world, cls):
    async with reopened_while_held(world, 'setup_hook', cls=cls) as (_, old, _):
        with pytest.raises(discord.ClientException, match='closed and cleared'):
            await ended(old, 'the old start() to end')
        assert world.history == [DEFAULT]
        assert len(world.live) == 1


@pytest.mark.asyncio
async def test_connect_from_before_clear_ends(world):
    async with reopened_while_held(world, 'before_identify_hook') as (_, old, _):
        await ended(old, 'the old start() to end')
        assert world.history == [DEFAULT, DEFAULT]
        assert len(world.live) == 1


# OldLoginGoesOn: an old login() writes what it gets into the reopened client, and runs setup_hook there


class CountsSetups(Client):
    """Remembers which tasks ran setup_hook, and can hold the reply to its first application_info()."""

    def __init__(self, **options):
        super().__init__(**options)
        self.setups = []
        self.hold = None

    async def setup_hook(self):
        self.setups.append(asyncio.current_task())

    async def application_info(self):
        application = await super().application_info()
        if self.hold is not None:
            gate, self.hold = self.hold, None
            await gate()
        return application


USER, APPLICATION = '/users/@me', '/oauth2/applications/@me'


@contextlib.asynccontextmanager
async def reopened_while_repeating(world, client, path, failures=1):
    """Discord answers the old login with 500, so that repeats this request after a pause. Meanwhile, the client is reopened.

    Gives the old start() and the new one. That may have to wait until the old one has its reply.
    """
    world.rest.plans.extend(http.Fault(500, only=('GET', path)) for _ in range(failures))
    async with client:
        old = world.start(client)
        await until(lambda: len(world.rest.plans) < failures, 'the error 500')
        await close(client)
    client.clear()
    async with client:
        new = world.start(client)
        yield old, new
        await closed(client, new)


@pytest.mark.parametrize('path', [USER, APPLICATION])
@pytest.mark.asyncio
async def test_login_that_repeats_a_request_stops_after_clear(world, path):
    client = world.client(CountsSetups)
    async with reopened_while_repeating(world, client, path) as (old, new):
        clock.skip(1)
        with pytest.raises(discord.ClientException, match='closed and cleared'):
            await ended(old, 'the old start() to end')
        await world.ready(client, new)
        assert client.setups == [new]
        assert len(world.live) == 1


@pytest.mark.parametrize('reply', ['user', 'application'])
@pytest.mark.asyncio
async def test_login_from_before_clear_changes_nothing(world, reply):
    client, gate = world.client(CountsSetups), world.gate()
    if reply == 'application':
        client.hold = gate
    else:
        static_login = client.http.static_login

        async def log_in_slowly(token):
            client.http.static_login = static_login
            user = await static_login(token)
            await gate()
            return user

        client.http.static_login = log_in_slowly
    async with client:
        old = world.start(client)
        await gate.reached()
        await close(client)
    client.clear()
    async with client:
        new, _ = await world.connected(client)
        before = client.user, client.application, client.http.token
        gate.open()
        with pytest.raises(discord.ClientException, match='closed and cleared'):
            await ended(old, 'the old start() to end')
        assert all(a is b for a, b in zip(before, (client.user, client.application, client.http.token)))
        assert client.setups == [new]
        await closed(client, new)


# OldLoginTakesToken: an old login() that fails takes the token away from the reopened client


@pytest.mark.asyncio
async def test_failed_login_from_before_clear_leaves_the_token(world):
    client = world.client()
    async with reopened_while_repeating(world, client, USER, failures=5) as (old, new):
        end = time.monotonic() + LIMIT
        while not old.done():
            assert time.monotonic() < end, 'the old start() goes on'
            clock.skip(1)
            await asyncio.sleep(0.01)
        with pytest.raises(discord.DiscordServerError):
            old.result()
        await world.ready(client, new)
        assert client.http.token == world.gateway.token


@pytest.mark.asyncio
async def test_failed_login_puts_the_old_token_back(world):
    client = world.client()
    async with client:
        await client.login(world.gateway.token)
        world.rest.expect(401)
        with pytest.raises(discord.LoginFailure):
            await client.login('wrong')
        assert client.http.token == world.gateway.token


# OldCloseGoesOn: a close() of a bot that still unloads a cog ends the reopened bot


class Bot(Waits, commands.Bot):
    def __init__(self, **options):
        super().__init__('!', help_command=None, **options)


class SlowCog(commands.Cog):
    def __init__(self, gate):
        self.gate = gate

    async def cog_unload(self):
        await self.gate()


class OtherCog(commands.Cog):
    pass


@pytest.mark.parametrize('last', [False, True])
@pytest.mark.asyncio
async def test_bot_close_from_before_clear_leaves_the_reopened_bot(world, last):
    """The slow cog is the first one to be unloaded, or the last one."""
    bot, gate = world.client(Bot), world.gate()
    for cog in (OtherCog(), SlowCog(gate)) if last else (SlowCog(gate), OtherCog()):
        await bot.add_cog(cog)
    old, _ = await world.connected(bot)
    first = asyncio.create_task(bot.close())
    await gate.reached()
    await closed(bot, old)
    bot.clear()

    new, _ = await world.connected(bot)
    await bot.add_cog(OtherCog())
    gate.open()
    await ended(first, 'the first close()')
    assert not bot.is_closed()
    assert list(bot.cogs) == ['OtherCog']
    assert len(world.live) == 1
    await closed(bot, new)
    assert not bot.cogs


@pytest.mark.asyncio
async def test_bot_close_from_before_clear_leaves_new_extensions(world, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    for name, teardown in ('ext_slow', 'await bot.gate()'), ('ext_other', 'pass'):
        (tmp_path / f'{name}.py').write_text(f'async def setup(bot): pass\nasync def teardown(bot): {teardown}\n')
    bot = world.client(Bot)
    gate = bot.gate = world.gate()
    await bot.load_extension('ext_slow')
    await bot.load_extension('ext_other')
    old, _ = await world.connected(bot)
    first = asyncio.create_task(bot.close())
    await gate.reached()
    await closed(bot, old)
    bot.clear()

    new, _ = await world.connected(bot)
    await bot.load_extension('ext_other')
    gate.open()
    await ended(first, 'the first close()')
    assert not bot.is_closed()
    assert list(bot.extensions) == ['ext_other']
    await closed(bot, new)
    assert not bot.extensions


@pytest.mark.asyncio
async def test_bot_close_waits_for_the_closing_of_another_call(world):
    bot, gate, held = world.client(Bot), world.gate(), world.gate()
    await bot.add_cog(SlowCog(gate))
    task, _ = await world.connected(bot)
    close_http = bot.http.close

    async def close_slowly():
        await held()
        await close_http()

    bot.http.close = close_slowly
    first = asyncio.create_task(bot.close())
    await gate.reached()
    second = asyncio.create_task(bot.close())
    await held.reached()
    gate.open()
    await settle()
    assert not first.done()
    held.open()
    await ended(first, 'the first close()')
    assert second.done() and bot.http._HTTPClient__session.closed
    await ended(task, 'start() to end')


# OldLoopDisturbsNew: the old connect() dispatches `disconnect` to the reopened client, or closes it


class CountsDisconnects(HeldClient):
    disconnects = 0

    async def on_disconnect(self):
        self.disconnects += 1


@pytest.mark.parametrize('reconnect', [True, False])
@pytest.mark.asyncio
async def test_connect_from_before_clear_is_quiet(world, reconnect):
    options = {'cls': CountsDisconnects, 'reconnect': reconnect}
    async with reopened_while_held(world, 'before_identify_hook', **options) as (client, old, new):
        await ended(old, 'the old start() to end')
        await settle()
        assert client.disconnects == 0
        assert not client.is_closed()
        assert not new.done()
        assert len(world.live) == 1


@pytest.mark.asyncio
async def test_request_to_reconnect_from_before_clear_is_quiet(world, caplog):
    caplog.set_level('DEBUG', logger='discord.gateway')

    class Recorder(Client):
        def __init__(self, **options):
            super().__init__(**options)
            self.events = []

        def dispatch(self, event, /, *args, **kwargs):
            self.events.append(event)
            super().dispatch(event, *args, **kwargs)

    world.server.plans.append(Plan(first=None))
    client = world.client(Recorder)
    old = world.start(client)
    connection = await world.connection(1)
    await connection.seen()
    # The client answers RECONNECT with a close frame and waits for ours. Its close() ends that wait.
    connection.pause()
    await send(connection, RECONNECT)
    await until(lambda: 'Received RECONNECT opcode.' in caplog.messages, 'the client to read it')
    closing = asyncio.create_task(client.close())
    await asyncio.sleep(0)
    await clear_at_once(client)
    # Before Python 3.12, connect() hears of the request only now
    client.events.clear()

    await ended(closing, 'close()')
    await ended(old, 'the old start() to end')
    assert client.events == []
    await connection.abort()


# ClearDuringClose: clear() while the client is closing lets the old closing end the reopened client


@pytest.mark.asyncio
async def test_clear_raises_while_closing(world):
    client, gate = world.client(), world.gate()
    await clean_up_with(client, gate)
    task, _ = await world.connected(client)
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
async def test_restart_loop(world):
    class Listening(Client):
        ready = 0

        async def on_ready(self):
            self.ready += 1
            self.closing = asyncio.create_task(self.close())

    client = world.client(Listening)

    async def restart():
        for _ in range(3):
            client.http.connector = aiohttp.TCPConnector(limit=0)
            await client.start(world.gateway.token)
            client.clear()  # at once, without another await

    await ended(asyncio.create_task(restart()), 'three rounds')
    assert client.ready == 3
    assert len(world.gateway.sessions) == 3


@pytest.mark.asyncio
async def test_start_returns_after_the_closing(world):
    class Listening(Client):
        disconnects = 0

        async def on_disconnect(self):
            self.disconnects += 1

    client, gate, order = world.client(Listening), world.gate(), []

    async def cleanup():
        await gate()
        order.append('cleaned up')

    await clean_up_with(client, cleanup)
    task, connection = await world.connected(client)
    task.add_done_callback(lambda _: order.append('returned'))
    closing = asyncio.create_task(client.close())
    await gate.reached()
    await hang_up(connection, 4000)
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
async def test_fatal_code_on_a_dying_connection_ends_start(world, end_of_stream_with_close):
    client = world.client()
    task, connection = await world.connected(client)
    await hang_up(connection, 4004)

    with pytest.raises(discord.ConnectionClosed) as caught:
        await ended(task, 'start() to raise')
    assert caught.value.code == 4004
    assert client.is_closed()
    assert world.history == [DEFAULT]


@pytest.mark.asyncio
async def test_expired_session_on_a_dying_connection_is_not_resumed(world, end_of_stream_with_close):
    client = world.client()
    task, connection = await world.connected(client)
    await hang_up(connection, 4009)

    second = await world.connection(2, logged_in=True)
    assert (path(second), login(second)) == (DEFAULT, IDENTIFY)
    await closed(client, task)


# ReconnectFalseIgnored: connect(reconnect=False) reconnects after a lost connection


@pytest.mark.parametrize('cls', [Client, ShardedClient])
@pytest.mark.parametrize('how', [4000, 4007, 4009, 'network', 'silence'])
@pytest.mark.asyncio
async def test_lost_connection_ends_start_without_reconnect(world, how, cls):
    client = world.client(cls, shard_count=1)
    task, connection = await world.connected(client, reconnect=False)
    await settle()
    if isinstance(how, int):
        await hang_up(connection, how)
    elif how == 'network':
        await connection.abort()
    else:
        clock.skip(61)

    with pytest.raises(discord.ConnectionClosed) as caught:
        await ended(task, 'start() to raise')
    if isinstance(how, int):
        assert caught.value.code == how
    assert client.is_closed()
    assert world.history == [DEFAULT]


@pytest.mark.parametrize('cls', [Client, ShardedClient])
@pytest.mark.asyncio
async def test_connection_lost_before_the_login_ends_start_without_reconnect(world, cls):
    # Discord asks for a reconnect, which is followed. The next connection is lost
    client = world.client(cls, shard_count=1)
    task, first = await world.connected(client, reconnect=False)
    world.server.hosts[RESUME_HOST] = Plan(first=4000)
    await send(first, RECONNECT)

    with pytest.raises(discord.ConnectionClosed):
        await ended(task, 'start() to raise')
    assert client.is_closed()
    assert world.history == [DEFAULT, RESUME_HOST]


@pytest.mark.parametrize('cls', [Client, ShardedClient])
@pytest.mark.asyncio
async def test_start_without_reconnect_returns_after_code_1000(world, cls):
    client = world.client(cls, shard_count=1)
    task, connection = await world.connected(client, reconnect=False)
    await hang_up(connection, 1000)

    await ended(task, 'start() to return')
    assert client.is_closed()
    assert world.history == [DEFAULT]


# CloseCalledTwice: connect() calls the bot's own close() again after the bot closed itself


@pytest.mark.asyncio
async def test_overridden_close_runs_once(world):
    class Counting(Client):
        calls = 0

        async def on_ready(self):
            await self.close()

        async def close(self):
            self.calls += 1
            await super().close()

    client = world.client(Counting)
    async with client:  # as in Client.run
        await ended(world.start(client, reconnect=False), 'start() to return')
    assert client.calls == 1


# PrivilegedLeavesOpen: PrivilegedIntentsRequired is raised with the client and its HTTP session still open


@pytest.mark.asyncio
async def test_privileged_intents_required_closes_the_client(world):
    world.server.hosts[DEFAULT] = Plan(login=4014)
    client = world.client()

    with pytest.raises(discord.PrivilegedIntentsRequired):
        await ended(world.start(client), 'start() to raise')
    assert client.is_closed()
    assert [session.closed for session in world.http_sessions] == [True]


# CloseWaitsForItself: a cleanup that calls close() makes the closing wait for itself. Without the fix for
# CancelledClose this is a RuntimeError, which is one way to get CloseStepRaises


@pytest.mark.asyncio
async def test_cleanup_calls_close(world):
    client = world.client()
    await clean_up_with(client, lambda: client.close())
    task, connection = await world.connected(client)

    await ended(asyncio.create_task(client.close()), 'close()')
    await ended(task, 'start() to return')
    await until(lambda: connection.closed, 'the connection to close')


# What works and has to stay that way


@pytest.mark.asyncio
async def test_connection_that_worked_is_resumed_without_a_pause(world):
    client = world.client()
    task, connection = await world.connected(client)

    # The first one worked because of READY, the second one because of RESUMED
    for number in (2, 3):
        await held(client)
        await hang_up(connection, 4000)
        connection = await world.connection(number, logged_in=True)
        await until(lambda: world.gateway.sessions['1'].connection is not None, 'RESUMED')
        await settle()
        assert connection.conn.data(RESUME)[0]['session_id'] == '1'
    assert world.history == [DEFAULT, RESUME_HOST, RESUME_HOST]
    await closed(client, task)


@pytest.mark.parametrize('code', [4004, 4010, 4011, 4012, 4013])
@pytest.mark.asyncio
async def test_fatal_close_code_ends_start(world, code):
    world.server.hosts[DEFAULT] = Plan(login=code)
    client = world.client()

    with pytest.raises(discord.ConnectionClosed) as caught:
        await ended(world.start(client), 'start() to raise')
    assert caught.value.code == code
    assert client.is_closed()
    assert world.history == [DEFAULT]


@pytest.mark.asyncio
async def test_session_is_resumed_after_a_fallback_was_dropped(world):
    # The client always tries the session that it has first, and Discord invalidates it if it is gone
    client = world.client()
    task, first = await world.connected(client)
    world.server.hosts[RESUME_HOST] = Plan(refuse=503)
    world.server.plans.extend([Plan(refuse=503), Plan(login=4000)])
    await send(first, RECONNECT)

    second, third = await world.connection(2, logged_in=True), await world.connection(3, logged_in=True)
    assert login(second) == IDENTIFY
    assert third.conn.data(RESUME)[0]['session_id'] == '1'
    await closed(client, task)


@pytest.mark.parametrize('request_', [RECONNECT, INVALID_SESSION], ids=['RECONNECT', 'INVALID_SESSION'])
@pytest.mark.asyncio
async def test_discord_can_ask_for_a_reconnect_without_reconnect(world, request_):
    client = world.client()
    task, first = await world.connected(client, reconnect=False)
    await send(first, request_, None if request_ == RECONNECT else False)

    second = await world.connection(2, logged_in=True)
    assert login(second) == (RESUME if request_ == RECONNECT else IDENTIFY)
    await closed(client, task)


@pytest.mark.asyncio
async def test_disconnect_event_when_closed_while_reading(world):
    class Listening(Client):
        async def on_disconnect(self):
            pass

    client = world.client(Listening)
    task, _ = await world.connected(client)
    await settle()
    await closed(client, task)


@pytest.mark.parametrize('own_loop', [False, True])
@pytest.mark.asyncio
async def test_dispatch_from_another_thread(world, own_loop):
    """For example the `after` callback of VoiceClient.play, or a web server that runs next to the bot."""
    where = []

    class Listening(Client):
        async def on_song_end(self):
            where.append((threading.current_thread(), asyncio.get_running_loop()))

    client = world.client(Listening)
    task, _ = await world.connected(client)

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
async def test_connector_of_the_user_is_kept(world):
    first, second = aiohttp.TCPConnector(limit=7), aiohttp.TCPConnector(limit=8)
    client = world.client(connector=first)
    task, _ = await world.connected(client)
    assert client.http.connector is first
    await closed(client, task)
    client.clear()

    client.http.connector = second
    task, _ = await world.connected(client)
    assert client.http.connector is second
    await closed(client, task)


@pytest.mark.asyncio
async def test_clear_while_connected_keeps_the_connection(world):
    client = world.client()
    task, first = await world.connected(client)

    client.clear()
    assert client.user is not None  # It's still logged in
    await settle()
    assert not first.closed
    await send(first, RECONNECT)

    second = await world.connection(2, logged_in=True)
    assert second.conn.data(RESUME)[0]['session_id'] == '1'
    await closed(client, task)


@pytest.mark.asyncio
async def test_sharded_client_between_clear_and_start(world):
    class Listening(ShardedClient):
        songs = 0

        async def on_song_end(self):
            self.songs += 1

    client = world.client(Listening, shard_count=1)
    task, _ = await world.connected(client)
    await closed(client, task)
    client.clear()

    client.dispatch('song_end')
    await until(lambda: client.songs == 1, 'on_song_end')
    await close(client)
    await close(client)


@pytest.mark.parametrize('enter', [False, True])
@pytest.mark.asyncio
async def test_sharded_restart_loop(world, enter):
    world.gateway.interval = 20
    client = world.client(ShardedClient, shard_count=1)
    async with client if enter else contextlib.nullcontext():
        for number in (1, 2, 3):
            task, connection = await world.connected(client)
            await until(lambda: heartbeats(connection) >= 3, 'heartbeats')
            await closed(client, task)
            await until(lambda: connection.closed, 'the connection to close')
            assert connection.conn.client_code == 1000
            assert len(world.server.wires) == number
            reopen(client)


@pytest.mark.asyncio
async def test_sharded_close_before_clear(world):
    # A sharded start() doesn't always wait for the closing. close() does, also if start() has returned
    client, gate = world.client(ShardedClient, shard_count=1), world.gate()
    await clean_up_with(client, gate)
    task, connection = await world.connected(client)
    closing = asyncio.create_task(client.close())
    await gate.reached()
    await send(connection, RECONNECT)
    await until(lambda: connection.closed, 'the shard to leave')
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
    task, _ = await world.connected(client)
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
async def test_close_from_a_hook(world, hook, wait):
    async def run(self, *args, **kwargs):
        if wait:
            await self.close()
        else:
            self.closing = asyncio.create_task(self.close())

    client = world.client(type('Closing', (Client,), {hook: run}))
    await ended(world.start(client), 'start() to return')
    assert client.is_closed()


@pytest.mark.asyncio
async def test_start_can_be_cancelled_while_closing(world):
    world.delay = 1000.0
    world.server.hosts[DEFAULT] = Plan(refuse=0)
    client, gate = world.client(), world.gate()
    await clean_up_with(client, gate)
    task = world.start(client)
    await until(lambda: 'pause' in world.history, 'a pause')
    closing = asyncio.create_task(client.close())
    await gate.reached()
    await settle()

    task.cancel()
    await until(task.done, 'start() to end')
    assert not closing.done()
    gate.open()
    await ended(closing, 'close()')


@pytest.mark.asyncio
async def test_pauses_leave_nothing_behind(world, caplog):
    # pytest would keep the logged exceptions with all that their tracebacks refer to
    caplog.set_level('CRITICAL', logger='discord')
    world.server.hosts[DEFAULT] = Plan(refuse=0)
    client = world.client()
    task = world.start(client)

    async def futures_after(pauses):
        await until(lambda: world.history.count('pause') >= pauses, f'{pauses} pauses')
        gc.collect()
        return sum(type(thing) is asyncio.Future for thing in gc.get_objects())

    before = await futures_after(5)
    assert await futures_after(55) < before + 25
    await closed(client, task)


@pytest.mark.asyncio
async def test_login_again_while_a_sharded_client_is_connected(world):
    client = world.client(ShardedClient, shard_count=1)
    task, first = await world.connected(client)
    await client.login(world.gateway.token)

    # connect() already waits for the shards' queue, so a new queue would only show the second time
    await send(first, RECONNECT)
    second = await world.connection(2, logged_in=True)
    await second.seen()
    await send(second, RECONNECT)
    await world.connection(3, logged_in=True)
    await closed(client, task)


@pytest.mark.asyncio
async def test_cleanup_calls_connect(world):
    client = world.client()
    await clean_up_with(client, lambda: client.connect())
    task, _ = await world.connected(client)

    await ended(asyncio.create_task(client.close()), 'close()')
    await ended(task, 'start() to return')


@pytest.mark.asyncio
async def test_start_after_close_without_clear(world):
    client = world.client()
    task, _ = await world.connected(client)
    await closed(client, task)

    with pytest.raises(RuntimeError, match='Session is closed'):
        await ended(world.start(client))


@pytest.mark.parametrize('method', ['connect', 'start'])
def test_closed_client_in_a_second_event_loop(monkeypatch, method):
    client = Client(intents=discord.Intents.none(), guild_ready_timeout=0.01)

    async def use():
        async with World.running(monkeypatch) as world:
            world.serve(client)
            task, _ = await world.connected(client)
            await closed(client, task)

    async def use_again():
        # There was no clear(), so the client is closed and there is nothing to do
        async with World.running(monkeypatch) as world:
            world.serve(client)
            if method == 'connect':
                await ended(asyncio.create_task(client.connect()), 'connect() to return')
            else:
                client.http.connector = aiohttp.TCPConnector(limit=0)
                await ended(world.start(client), 'start() to return')
                await client.http.close()
            assert world.history == []

    asyncio.run(use())
    asyncio.run(use_again())


def test_client_in_a_second_event_loop(monkeypatch):
    client = Client(intents=discord.Intents.none(), guild_ready_timeout=0.01)

    async def use():
        async with World.running(monkeypatch) as world:
            world.serve(client)
            if client.is_closed():
                reopen(client)
            async with client:
                task = world.start(client)
                await ended(asyncio.create_task(client.wait_until_ready()), 'wait_until_ready()')
                await closed(client, task)
            assert len(world.gateway.sessions) == 1

    for _ in range(2):
        asyncio.run(use())


@pytest.mark.filterwarnings('ignore:coroutine .* was never awaited:RuntimeWarning')
@pytest.mark.asyncio
async def test_dispatch_before_the_client_has_a_loop(world):
    class Listening(Client):
        async def on_song_end(self):
            pass

    with pytest.raises(AttributeError, match='loop attribute cannot be accessed'):
        world.client(Listening).dispatch('song_end')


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
async def test_from_the_first_connection_to_the_last(world):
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

    def say(content):
        author, id = payloads.user(2), next(ids)
        world.server.dispatch('MESSAGE_CREATE', payloads.message(id, author=author, content=content))

    ids = itertools.count(100)
    client = world.client(Recorder, intents=discord.Intents(dm_messages=True))
    world.gateway.interval = 50
    task, first = await world.connected(client)
    await saw('ready')
    say('one')
    await saw('one')

    # The network fails, and something happens before the client is back
    await first.abort()
    say('two')
    say('three')
    second = await world.connection(2, logged_in=True)
    assert (path(second), login(second)) == (RESUME_HOST, RESUME)
    await saw('disconnect', 'two', 'three', 'resumed')
    say('four')
    await saw('four')
    await until(lambda: heartbeats(second) >= 3, 'heartbeats')

    # Discord ends the session
    await held(client)
    await send(second, INVALID_SESSION, False)
    third = await world.connection(3, logged_in=True)
    assert (path(third), login(third)) == (DEFAULT, IDENTIFY)
    await saw('disconnect', 'ready')
    say('five')
    await saw('five')
    assert world.live == [third]
    assert world.history == [DEFAULT, RESUME_HOST, DEFAULT]

    await closed(client, task)
    await until(lambda: third.closed, 'the connection to close')
    assert third.conn.client_code == 1000
    assert client.is_closed()
    assert not client.is_ready()
    await saw('disconnect')

    # The same client once more. It starts from nothing, also after a lost connection
    client.clear()
    assert not client.is_closed()
    task, fourth = await world.connected(client)
    assert (path(fourth), login(fourth)) == (DEFAULT, IDENTIFY)
    await saw('ready')
    await fourth.abort()
    say('six')
    fifth = await world.connection(5, logged_in=True)
    assert (path(fifth), login(fifth)) == (RESUME_HOST, RESUME)
    assert fifth.conn.data(RESUME)[0]['session_id'] == '3'
    await saw('disconnect', 'six', 'resumed')
    assert world.live == [fifth]

    await closed(client, task)
    await until(lambda: fifth.closed, 'the connection to close')
    assert fifth.conn.client_code == 1000
    assert client.is_closed()
    await saw('disconnect')
