"""Discord's side of the gateway, for tests of how a real client connects, resumes, reconnects and closes.

FakeGateway is a server on 127.0.0.1. HTTP answers the two calls that Client.login makes. The gateway has two
paths: /gw is the default gateway, and /resume is the resume URL that READY names. A plan decides what happens to
one attempt to connect. Without a plan the attempt succeeds.

FakeGateway.run() also looks after what a test leaves behind. It closes the clients, and fails the test if there was
an error in the background, or if a task, a thread, an HTTP session or a socket is still there after that.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import json
import logging
import random
import threading
import time

import aiohttp
import yarl
from aiohttp import web

import discord
from discord.backoff import ExponentialBackoff
from discord.gateway import DiscordWebSocket
from discord.http import Route

DISPATCH, HEARTBEAT, IDENTIFY, RESUME, RECONNECT, INVALID_SESSION, HELLO, HEARTBEAT_ACK = 0, 1, 2, 6, 7, 9, 10, 11

DEFAULT, RESUME_HOST = '/gw', '/resume'

LIMIT = 10.0  # Seconds until a test gives up on something that should happen. It decides only when to fail.


async def until(condition, what='the condition'):
    """Wait for condition(). The time is real time, so FakeGateway.skip doesn't shorten it."""
    end = time.monotonic() + LIMIT
    while not condition():
        assert time.monotonic() < end, f'waited {LIMIT:.0f} s for {what}'
        await asyncio.sleep(0.002)


async def ended(task, what='the task to end'):
    """Wait until a task ends by itself. Returns its result, or raises its exception."""
    await until(task.done, what)
    return task.result()


async def settle():
    """Let every task run until it waits for the network, a timer or the test."""
    for _ in range(50):
        await asyncio.sleep(0)


def json_response(data):
    # The library compares the whole header, so it must not have a charset
    return web.Response(body=json.dumps(data).encode(), content_type='application/json')


BOT = {'id': '1', 'username': 'bot', 'discriminator': '0', 'avatar': None, 'global_name': None, 'bot': True}
APPLICATION = {
    'id': '1',
    'name': 'application',
    'description': '',
    'icon': None,
    'verify_key': '',
    'flags': 0,
    'bot_public': True,
    'bot_require_code_grant': False,
    'owner': {**BOT, 'id': '2', 'username': 'owner'},
}


def message_data(content):
    return {
        'id': '100',
        'channel_id': '3',
        'author': {**BOT, 'id': '2', 'username': 'owner', 'bot': False},
        'content': content,
        'timestamp': '2023-11-14T22:13:20+00:00',
        'edited_timestamp': None,
        'tts': False,
        'mention_everyone': False,
        'mentions': [],
        'mention_roles': [],
        'attachments': [],
        'embeds': [],
        'pinned': False,
        'type': 0,
    }


class Session:
    """What Discord remembers of a login. It keeps the events that the client may have missed."""

    def __init__(self, id):
        self.id = id
        self.alive = True
        self.connection = None
        self.events = []

    async def dispatch(self, name, data):
        """An event happens. It is sent now if the client is connected, and otherwise after it resumes."""
        self.events.append({'op': DISPATCH, 't': name, 's': len(self.events) + 1, 'd': data})
        if self.connection is not None:
            await self.connection.send_json(self.events[-1])


class Connection:
    """Discord's end of one WebSocket."""

    def __init__(self, gateway, request, socket):
        self.gateway = gateway
        self.path = request.path
        self.query = dict(request.query)
        self.open = True
        self.received = []
        self.session = None
        self.close_code = None  # what the client closed with. None if we closed, or if the network failed
        self._transport = request.transport
        self._socket = socket
        self._reading = True
        self._pongs = 0
        self._closing = asyncio.Lock()

    # What the client did

    def data(self, op):
        """The payloads with this op code that the client sent."""
        return [message['d'] for message in self.received if message['op'] == op]

    @property
    def login(self):
        """IDENTIFY, RESUME, or None if the client hasn't logged in yet."""
        return next((message['op'] for message in self.received if message['op'] in (IDENTIFY, RESUME)), None)

    @property
    def heartbeats(self):
        return len(self.data(HEARTBEAT))

    # What Discord does

    async def send_json(self, message):
        await self._socket.send_str(json.dumps(message))

    async def send(self, op, data=None):
        await self.send_json({'op': op, 'd': data, 's': None, 't': None})

    async def hello(self, interval=41.25):
        await self.send(HELLO, {'heartbeat_interval': interval * 1000})

    async def logged_in(self):
        await until(lambda: self.login is not None or not self._reading, 'the client to log in')
        if self.login is None:
            raise ConnectionResetError('the client left')

    async def client_reads(self):
        """Wait until the client reads from this connection. It is there earlier at our end than at the client's."""
        await self._socket.ping()
        await until(lambda: self._pongs, 'the client to read')

    async def answer_login(self):
        """READY for an IDENTIFY. For a RESUME the missed events and RESUMED, or INVALID_SESSION."""
        if self.login == IDENTIFY:
            self.session = Session(f'session-{len(self.gateway.sessions) + 1}')
            self.gateway.sessions.append(self.session)
            self.session.connection = self
            await self.session.dispatch('READY', self._ready())
            return

        resume = self.data(RESUME)[0]
        session = next((s for s in self.gateway.sessions if s.id == resume['session_id'] and s.alive), None)
        if session is None:
            return await self.send(INVALID_SESSION, False)
        for event in session.events[resume['seq'] :]:
            await self.send_json(event)
        self.session, session.connection = session, self
        await session.dispatch('RESUMED', {})

    def _ready(self):
        return {
            'v': 10,
            'user': BOT,
            'guilds': [],
            'shard': self.data(IDENTIFY)[0].get('shard', [0, 1]),
            'session_id': self.session.id,
            'resume_gateway_url': self.gateway.url(RESUME_HOST),
            'application': {'id': '1', 'flags': 0},
        }

    async def close(self, code):
        self._leave()
        async with self._closing:
            await self._socket.close(code=code)

    def abort(self):
        """The network fails. The client gets no close frame."""
        self._leave()
        self._transport.abort()

    def stop_reading(self):
        """Leave what the client sends unanswered from now on."""
        self._transport.pause_reading()

    def _leave(self):
        if self.session is not None and self.session.connection is self:
            self.session.connection = None

    async def _follow(self, plan):
        script = asyncio.create_task(self._run(plan))
        with contextlib.suppress(ConnectionError):
            while True:
                message = await self._socket.receive()
                if message.type is aiohttp.WSMsgType.PONG:
                    self._pongs += 1
                    continue
                if message.type is aiohttp.WSMsgType.CLOSE:
                    # WebSocketResponse.close_code is also 1000 if the stream ends without a close frame
                    self.close_code = message.data
                if message.type is not aiohttp.WSMsgType.TEXT:
                    break
                message = json.loads(message.data)
                self.received.append(message)
                if message['op'] == HEARTBEAT:
                    # The client may be gone, with its close frame still unread
                    with contextlib.suppress(ConnectionError):
                        await self.send(HEARTBEAT_ACK)
        # The end can also be our own close(), which is still waiting for the client's answer
        self._reading = False
        await asyncio.wait([script])
        async with self._closing:
            self.open = False
        self._leave()
        if self.session is not None and self.close_code in (1000, 1001):
            self.session.alive = False

    async def _run(self, plan):
        try:
            await plan(self)
        except ConnectionError:
            pass  # the client was faster
        except Exception as exc:
            self.gateway.errors.append(f'in the fake gateway: {exc!r}')


# Plans. Instead of one of these, an int refuses the attempt with that HTTP status, and None hangs up without an answer.


async def accept(connection):
    await connection.hello()
    await connection.logged_in()
    await connection.answer_login()


async def silent(connection):
    """Discord accepts the connection and never says HELLO."""


async def silent_after_hello(connection):
    await connection.hello()


def beating(interval):
    """Accept, and ask for a heartbeat every so many seconds."""

    async def plan(connection):
        await connection.hello(interval)
        await connection.logged_in()
        await connection.answer_login()

    return plan


def drop(code):
    """Close before HELLO."""

    async def plan(connection):
        await connection.close(code)

    return plan


def refuse_login(code):
    """Say HELLO, and answer the login with a close code."""

    async def plan(connection):
        await connection.hello()
        await connection.logged_in()
        await connection.close(code)

    return plan


async def invalidate(connection):
    """Say HELLO, and answer the login with INVALID_SESSION."""
    await connection.hello()
    await connection.logged_in()
    await connection.send(INVALID_SESSION, False)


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


class _NoPause:
    # Without this the client waits 5 seconds before every IDENTIFY but the first
    async def before_identify_hook(self, shard_id, *, initial=False):
        pass


class Client(_NoPause, discord.Client):
    pass


class ShardedClient(_NoPause, discord.AutoShardedClient):
    pass


class _Errors(logging.Handler):
    def __init__(self, errors):
        super().__init__(logging.ERROR)
        self._errors = errors

    def emit(self, record):
        # The library also logs each planned retry as an error
        if not record.msg.startswith('Attempting a reconnect'):
            self._errors.append(self.format(record))


class FakeGateway:
    def __init__(self):
        self.plans = []  # for the next attempts, in this order
        self.hosts = {DEFAULT: accept, RESUME_HOST: accept}  # path -> plan of the attempts after those
        self.delay = 0.0  # what the client's backoff waits
        self.history = []  # the path of each attempt to connect, 'pause' for each backoff, 'short pause' after a refusal
        self.connections = []
        self.sessions = []
        self.errors = []  # what went wrong in the background. A test that expects an error takes it from here
        self.http_sessions = []  # every aiohttp session that the clients made
        self._gates = []
        self._clients = []
        self._starts = []
        self._skipped = 0.0
        self._port = None
        self._threads = set(threading.enumerate())

    @classmethod
    @contextlib.asynccontextmanager
    async def run(cls, monkeypatch):
        self = cls()
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(self._on_loop_error)
        clock = loop.time
        monkeypatch.setattr(loop, 'time', lambda: clock() + self._skipped, raising=False)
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

        app = web.Application()
        app.router.add_get('/api/users/@me', self._me)
        app.router.add_get('/api/oauth2/applications/@me', self._application)
        app.router.add_get('/api/applications/@me', self._application)
        app.router.add_get(DEFAULT, self._gateway)
        app.router.add_get(RESUME_HOST, self._gateway)
        runner = web.AppRunner(app, shutdown_timeout=0.1)
        logger, handler = logging.getLogger('discord'), _Errors(self.errors)
        logger.addHandler(handler)
        await runner.setup()
        try:
            await web.TCPSite(runner, '127.0.0.1', 0).start()
            self._port = runner.addresses[0][1]
            monkeypatch.setattr(Route, 'BASE', self.url('/api', 'http'))
            monkeypatch.setattr(DiscordWebSocket, 'DEFAULT_GATEWAY', yarl.URL(self.url(DEFAULT)))
            yield self
        finally:
            try:
                left = await self._clean_up(runner)
            finally:
                logger.removeHandler(handler)
                loop.set_exception_handler(None)
        assert not self.errors, 'errors in the background:\n' + '\n'.join(self.errors)
        assert not left, f'left behind after closing: {left}'

    def url(self, path, scheme='ws'):
        return f'{scheme}://127.0.0.1:{self._port}{path}'

    # Clients

    def client(self, cls=Client, **options):
        options.setdefault('guild_ready_timeout', 0.01)
        client = cls(intents=discord.Intents.none(), **options)
        self._clients.append(client)
        return client

    def start(self, client, **options):
        """Run client.start() in a task."""
        task = asyncio.create_task(client.start('token', **options))
        self._starts.append(task)
        return task

    async def connected(self, client, **options):
        """Start a client and wait until it is ready. Returns the task of start(), and the connection."""
        count = len(self.connections)
        task = self.start(client, **options)
        await self.ready(client, task)
        return task, self.connections[count]

    async def ready(self, client, task):
        await until(lambda: client.is_ready() or task.done(), 'the client to be ready')
        if task.done():
            task.result()
        assert client.is_ready(), 'start() returned before the client was ready'

    async def connection(self, number, *, login=False):
        """Wait for the connection with this number, starting at 1, and perhaps until the client has logged in there."""
        await until(lambda: len(self.connections) >= number, f'connection {number}, there was {self.history}')
        connection = self.connections[number - 1]
        if login:
            await until(lambda: connection.login is not None or not connection.open, f'a login on connection {number}')
            assert connection.login is not None, f'connection {number} was closed without a login'
        return connection

    def gate(self):
        self._gates.append(Gate())
        return self._gates[-1]

    # Time and what is there

    def skip(self, seconds):
        """Move the clock of the event loop forward, so that its timers run out."""
        self._skipped += seconds

    @property
    def live(self):
        """The connections that are open and logged in."""
        return [connection for connection in self.connections if connection.open and connection.login is not None]

    @property
    def threads(self):
        """The threads that were started since the test began, for example for heartbeats."""
        return [thread for thread in threading.enumerate() if thread not in self._threads]

    def _pause(self):
        self.history.append('pause')
        return self.delay

    def _short_pause(self, shortest, longest):
        assert 0 < shortest < longest <= 5
        self.history.append('short pause')
        return self.delay

    # The server

    async def _me(self, request):
        return json_response(BOT)

    async def _application(self, request):
        return json_response(APPLICATION)

    async def _gateway(self, request):
        self.history.append(request.path)
        plan = self.plans.pop(0) if self.plans else self.hosts[request.path]
        if plan is None:
            request.transport.abort()
            return web.Response()
        if isinstance(plan, int):
            return web.Response(status=plan)

        socket = web.WebSocketResponse(timeout=1.0, autoping=False)
        await socket.prepare(request)
        connection = Connection(self, request, socket)
        self.connections.append(connection)
        await connection._follow(plan)
        return socket

    # Cleaning up

    def _on_loop_error(self, loop, context):
        self.errors.append(f'in the event loop: {context["message"]}: {context.get("exception")!r}')

    def _left(self, runner):
        tasks = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
        sessions = [session for session in self.http_sessions if not session.closed]
        # What a client closes disappears here too, so this is empty when no socket is open at either end
        sockets = list(runner.server.connections)
        return [*tasks, *self.threads, *sessions, *sockets]

    async def _clean_up(self, runner):
        """Close the clients as a user would. Returns what is left after that, and ends it by force."""
        for gate in self._gates:
            gate.open()
        for site in list(runner.sites):
            await site.stop()
        closing = [asyncio.create_task(client.close()) for client in self._clients if not client.is_closed()]
        with contextlib.suppress(AssertionError):
            await until(lambda: not self._left(runner))
        left = [repr(thing) for thing in self._left(runner)]

        if left:
            for thread in self.threads:
                getattr(thread, 'stop', lambda: None)()
            for connection in self.connections:
                connection.abort()
            with contextlib.suppress(AssertionError):
                # Shard.reidentify can swallow a cancellation, so one may not be enough
                await until(lambda: not self._cancel_tasks())
            for session in self.http_sessions:
                await session.close()
        await runner.cleanup()

        # A failed task that nobody asked for its result reports the error when it is deleted
        closing.clear()
        self._starts.clear()
        gc.collect()
        await asyncio.sleep(0)
        return left

    def _cancel_tasks(self):
        tasks = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        return tasks
