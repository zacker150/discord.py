"""Real clients on the fake gateway, over real sockets, and a check of what they leave behind.

What Discord does comes from tests/fakes. This closes the clients as a user would, and fails the test if there was an error
in the background, or if a task, a thread, an HTTP session or a socket is still there after that.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import logging
import math
import threading
import time

from yarl import URL

import discord
from fakes.clock import settle
from fakes.gateway import Gateway, Server

HEARTBEAT, IDENTIFY, VOICE_STATE, RESUME, RECONNECT, INVALID_SESSION = 1, 2, 4, 6, 7, 9
DEFAULT, RESUME_HOST = '/gw', '/resume'

LIMIT = 10.0  # Seconds until a test gives up on something that should happen. It decides only when to fail.


async def until(condition, what='the condition'):
    """Wait for condition(). The time is real time, so clock.skip() doesn't shorten it."""
    end = time.monotonic() + LIMIT
    while not condition():
        assert time.monotonic() < end, f'waited {LIMIT:.0f} s for {what}'
        await asyncio.sleep(0.002)


async def ended(task, what='the task to end'):
    """Wait until a task ends by itself. Returns its result, or raises its exception."""
    await until(task.done, what)
    return task.result()


class Quick:
    # Every client waits 5 seconds before each login but the first. Here only the clock of Discord notices that.
    world: World

    async def before_identify_hook(self, shard_id, *, initial=False):
        if not initial:
            self.world.hold(5)


class Client(Quick, discord.Client):
    pass


class ShardedClient(Quick, discord.AutoShardedClient):
    pass


class _Errors(logging.Handler):
    def __init__(self, errors):
        super().__init__(logging.ERROR)
        self._errors = errors

    def emit(self, record):
        # The library also logs each planned retry as an error
        if not record.msg.startswith('Attempting a reconnect'):
            self._errors.append(self.format(record))


class World:
    """One bot's Discord, and the clients that a test starts."""

    def __init__(self, guilds=(), **options):
        loop = asyncio.get_running_loop()
        self.held = 0.0
        # Tests skip time, so Discord must not miss heartbeats
        self.gateway = Gateway(lambda: loop.time() + self.held, guilds, timeout=math.inf, **options)
        self.server = Server(self.gateway)
        self.errors = []  # What went wrong in the background. A test that expects an error takes it from here
        self._serving = contextlib.ExitStack()
        self._clients = []
        self._starts = []
        self._threads = set(threading.enumerate())

    @contextlib.asynccontextmanager
    async def running(self, monkeypatch):
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(self._on_loop_error)
        monkeypatch.setattr(threading, 'excepthook', lambda args: self.errors.append(f'in a thread: {args.exc_value!r}'))
        logger, handler = logging.getLogger('discord'), _Errors(self.errors)
        logger.addHandler(handler)
        try:
            async with self.server:
                try:
                    yield self
                finally:
                    left = await self._clean_up()
        finally:
            logger.removeHandler(handler)
            loop.set_exception_handler(None)
        assert not self.errors, 'errors in the background:\n' + '\n'.join(self.errors)
        assert not left, f'left behind after closing: {left}'

    def hold(self, seconds):
        """So much time passes for Discord. It doesn't run out any timers, as clock.skip() does."""
        self.held += seconds

    # Clients

    def client(self, cls=Client, *, shards=None, voice=(), **options):
        if shards is not None:
            options['shard_count'] = shards
        client = cls(**{'intents': discord.Intents.none(), 'guild_ready_timeout': 0.01, **options})
        client.world = self
        self._serving.enter_context(self.server.serving(client, shards=shards or 1, voice=voice))
        self._clients.append(client)
        return client

    def start(self, client):
        """Run client.start() in a task."""
        task = asyncio.create_task(client.start(self.gateway.token))
        self._starts.append(task)
        return task

    async def ready(self, client, task):
        await until(lambda: client.is_ready() or task.done(), 'the client to be ready')
        if task.done():
            task.result()
        assert client.is_ready(), 'start() returned before the client was ready'

    # Connections

    @property
    def wires(self):
        return self.server.wires

    @property
    def paths(self):
        """The path of each attempt to connect, and what a test added to the history of the server."""
        return [URL(step).path if '://' in step else step for step in self.server.history]

    @staticmethod
    def login(wire):
        """IDENTIFY, RESUME, or None if the client hasn't logged in yet."""
        return next((message['op'] for message in wire.conn.received if message['op'] in (IDENTIFY, RESUME)), None)

    async def wire(self, number):
        """Wait until the client has logged in on the connection with this number, starting at 1."""
        await until(lambda: len(self.wires) >= number, f'connection {number}, there was {self.paths}')
        wire = self.wires[number - 1]
        await until(lambda: self.login(wire) is not None or wire.closed, f'a login on connection {number}')
        assert self.login(wire) is not None, f'connection {number} was closed without a login'
        return wire

    async def signal(self, wire, op, data=None):
        wire.conn.signal(op, data)
        await wire.flush()

    # Cleaning up

    def _on_loop_error(self, loop, context):
        self.errors.append(f'in the event loop: {context["message"]}: {context.get("exception")!r}')

    def _runners(self):
        return [self.server.runner]

    def _left(self):
        tasks = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
        # What a client closes disappears here too, so this is empty when no socket is open at either end
        sockets = [connection for runner in self._runners() for connection in runner.server.connections]
        return [*tasks, *(thread for thread in threading.enumerate() if thread not in self._threads), *sockets]

    async def _clean_up(self):
        """Close the clients as a user would. Returns what is left after that, and ends it by force."""
        self.server.unblock()
        for runner in self._runners():
            for site in list(runner.sites):
                await site.stop()  # On Windows, a task waits for the next connection
        closing = [asyncio.create_task(client.close()) for client in self._clients if not client.is_closed()]
        with contextlib.suppress(AssertionError):
            await until(lambda: not self._left())
        left = [repr(thing) for thing in self._left()]

        if left:
            for thread in threading.enumerate():
                if thread not in self._threads:
                    getattr(thread, 'stop', lambda: None)()
            for wire in self.wires:
                await wire.abort()
            with contextlib.suppress(AssertionError):
                # Shard.reidentify can swallow a cancellation, so one may not be enough
                await until(lambda: not self._cancel_tasks())
            for client in self._clients:
                await client.http.close()
        self._serving.close()

        # A failed task that nobody asked for its result reports the error when it is deleted, and so does an HTTP session
        # that nobody closed
        closing.clear()
        self._starts.clear()
        self._clients.clear()
        gc.collect()
        await settle()
        return left

    def _cancel_tasks(self):
        tasks = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        return tasks
