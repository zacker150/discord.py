"""A small Discord on 127.0.0.1, and an unmodified AutoShardedClient talking to it.

Only two things are replaced: where the library connects to, and how long `discord/shard.py` sleeps.
"""

import asyncio
import contextlib
import json
import logging
import time
import types

import aiohttp
import yarl
from aiohttp import web

import discord
import discord.shard
from discord.gateway import DiscordWebSocket
from discord.http import Route

PATIENCE = 2.0  # Seconds to wait for something that takes milliseconds when it works.


class Clock:
    """Replaces asyncio.sleep in discord/shard.py: sleeps are short, or endless while frozen."""

    def __init__(self):
        self.frozen = False
        self.asleep = 0
        self.delay = 0.005

    async def sleep(self, _delay):
        self.asleep += 1
        try:
            while self.frozen:
                await asyncio.sleep(0.005)
            await asyncio.sleep(self.delay)
        finally:
            self.asleep -= 1

    async def wait_for_closing(self, closing, timeout):
        sleeping = asyncio.create_task(self.sleep(timeout))
        while not sleeping.done() and not closing.started:
            await asyncio.sleep(self.delay)
        sleeping.cancel()


class Connection:
    """The server's end of one gateway connection."""

    def __init__(self, server, ws, resume_path):
        self.server = server
        self.ws = ws
        self.shard = resume_path  # Set at once for a resume, else when IDENTIFY arrives.
        self.live = True
        self.close_code = None  # What the client closed this with, or 1006 if it just went away.
        self.ready = asyncio.Event()

    async def send(self, op, d=None, t=None, s=None):
        await self.ws.send_json({'op': op, 'd': d, 't': t, 's': s})

    async def drop(self, code=4000):
        await self.ws.close(code=code)

    def is_ready(self):
        self.ready.set()
        most_live = self.server.most_live
        most_live[self.shard] = max(most_live.get(self.shard, 0), len(self.server.live(self.shard)))

    async def serve(self):
        await self.send(10, {'heartbeat_interval': 41250})
        while True:
            msg = await self.ws.receive()
            if msg.type is not aiohttp.WSMsgType.TEXT:
                self.close_code = self.ws.close_code
                return
            data = msg.json()
            if data['op'] in (2, 6) and self.server.drop_logins:
                self.server.drop_logins -= 1
                await self.drop()
                return
            if data['op'] == 1:
                await self.send(11)
            elif data['op'] == 2:
                self.shard = data['d']['shard'][0]
                self.server.identifies.append(self.shard)
                if self.server.refuse_identifies:
                    await self.send(9, False)
                    continue
                await self.send(
                    0,
                    {
                        'user': USER,
                        'guilds': [],
                        'session_id': f'session-{self.shard}',
                        'resume_gateway_url': f'{self.server.url}/resume/{self.shard}',
                        'shard': data['d']['shard'],
                        'application': {'id': '1', 'flags': 0},
                    },
                    'READY',
                    1,
                )
                self.is_ready()
            elif data['op'] == 6:
                self.server.resumes.append(data['d']['session_id'])
                if self.server.forget_sessions:
                    await self.send(9, False)
                    continue
                if data['d']['session_id'] is not None:
                    self.shard = int(data['d']['session_id'].split('-')[1])
                await self.send(0, {}, 'RESUMED', 2)
                self.is_ready()


USER = {'id': '1', 'username': 'bot', 'discriminator': '0', 'avatar': None, 'global_name': None, 'bot': True}
APPLICATION = {
    'id': '1',
    'name': 'bot',
    'description': '',
    'icon': None,
    'rpc_origins': [],
    'bot_public': True,
    'bot_require_code_grant': False,
    'owner': USER,
    'team': None,
    'verify_key': '',
    'flags': 0,
}


class Discord:
    def __init__(self):
        self.connections = []
        self.attempts = 0
        self.refuse = False  # Answer 503 instead of opening a socket.
        self.drop_resumes_of = set()  # Shards whose resume host closes the socket before HELLO.
        self.drop_logins = 0  # How many of the next logins to answer by closing the socket.
        self.resumes = []  # The session ID of every RESUME.
        self.identifies = []  # The shard of every IDENTIFY.
        self.forget_sessions = False  # Answer every RESUME with INVALID_SESSION.
        self.refuse_identifies = False  # Answer every IDENTIFY with INVALID_SESSION.
        self.drop_before_hello = 0  # How many of the next sockets to close before HELLO.
        self.drop_code = 4000  # The close code for that.
        self.greeting = asyncio.Event()  # HELLO is only sent while this is set.
        self.greeting.set()
        self.waiting_for_hello = 0
        self.most_live = {}  # The most sockets each shard ever had at once.

    async def gateway(self, request):
        self.attempts += 1
        if self.refuse:
            return web.Response(status=503)
        ws = web.WebSocketResponse(autoclose=True)
        await ws.prepare(request)
        shard = request.match_info.get('shard')
        connection = Connection(self, ws, None if shard is None else int(shard))
        if self.drop_before_hello or connection.shard in self.drop_resumes_of:
            self.drop_before_hello = max(0, self.drop_before_hello - 1)
            await ws.close(code=self.drop_code)
            return ws
        self.connections.append(connection)
        try:
            self.waiting_for_hello += 1
            try:
                await self.greeting.wait()
            finally:
                self.waiting_for_hello -= 1
            await connection.serve()
        except ConnectionError:
            pass
        finally:
            connection.live = False
        return ws

    def live(self, shard):
        return [c for c in self.connections if c.live and c.ready.is_set() and c.shard == shard]

    async def start(self):
        app = web.Application()
        app.router.add_get('/users/@me', answer(USER))
        app.router.add_get('/oauth2/applications/@me', answer(APPLICATION))
        app.router.add_get('/', self.gateway)
        app.router.add_get('/resume/{shard}', self.gateway)
        self.runner = web.AppRunner(app, shutdown_timeout=0.1)
        await self.runner.setup()
        site = web.TCPSite(self.runner, '127.0.0.1', 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        self.url = f'ws://127.0.0.1:{self.port}'


def answer(data):
    async def handler(_):
        # The library only parses this exact content type.
        return web.Response(body=json.dumps(data).encode(), headers={'Content-Type': 'application/json'})

    return handler


class Bot(discord.AutoShardedClient):
    closes = 0

    async def close(self):
        self.closes += 1
        await super().close()

    async def before_identify_hook(self, shard_id, *, initial=False):
        pass  # The default sleeps 5 seconds, to obey the IDENTIFY rate limit.

    async def on_error(self, *_, **__):
        raise


class SetupError(Exception):
    """The test never got to the point. Not an AssertionError, so it can't pass for the bug."""


async def reopen(bot):
    """close() is done. Starts the client again, as clear() is documented to allow."""
    bot.clear()
    # clear() forgets the closed connector only with the gateway fixes, see ReopenClosedConnector there.
    bot.http.connector = discord.utils.MISSING
    await bot._async_setup_hook()  # What `async with bot` does.
    return asyncio.create_task(bot.start('token'))


async def until(condition, message, patience=PATIENCE, error=AssertionError):
    end = time.monotonic() + patience
    while not condition():
        if time.monotonic() >= end:
            raise error(message() if callable(message) else message)
        await asyncio.sleep(0.005)


async def spin(rounds):
    """Lets the event loop run exactly this many times."""
    for _ in range(rounds):
        await asyncio.sleep(0)


async def setup(condition, message, patience=10.0):
    await until(condition, message, patience, SetupError)


async def ends(task, message, patience=PATIENCE, error=AssertionError):
    """Waits for a task without cancelling it, and fails if it is still running."""
    done, _ = await asyncio.wait([task], timeout=patience)
    if not done:
        raise error(message() if callable(message) else message)


@contextlib.asynccontextmanager
async def running(monkeypatch, shards=2, wait=True, reconnect=True, connector=None, own_wait=False, **options):
    """Yields (discord, bot, clock, task), where the task is `bot.start()`. `own_wait` keeps the library's _Closing.wait."""
    logging.disable(logging.CRITICAL)
    server, clock = Discord(), Clock()
    vars(server).update(options)
    await server.start()
    monkeypatch.setattr(Route, 'BASE', f'http://127.0.0.1:{server.port}')
    if hasattr(discord.client, '_Closing') and not own_wait:  # Only with the proposed fixes.
        monkeypatch.setattr(
            discord.client._Closing, 'wait', lambda closing, timeout: clock.wait_for_closing(closing, timeout)
        )
    monkeypatch.setattr(DiscordWebSocket, 'DEFAULT_GATEWAY', yarl.URL(server.url + '/'))
    monkeypatch.setattr(discord.shard, 'asyncio', types.SimpleNamespace(**{**vars(asyncio), 'sleep': clock.sleep}))
    bot = Bot(intents=discord.Intents.none(), shard_count=shards, connector=connector)
    await bot._async_setup_hook()
    task = asyncio.create_task(bot.start('token', reconnect=reconnect))
    try:
        if wait:
            await setup(lambda: all(server.live(i) for i in range(shards)), 'the bot never started')
            await setup(lambda: len(bot.shards) == shards, 'shards missing')
        yield server, bot, clock, task
    finally:
        clock.frozen = False
        server.greeting.set()

        async def cancelled(*_, **__):
            raise asyncio.CancelledError

        bot.http.ws_connect = cancelled  # Else a launch that is retried forever can outlive the test.
        for _ in range(20):  # A cancellation can be swallowed.
            if task.done():
                break
            task.cancel()
            await asyncio.wait([task], timeout=0.05)
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(bot.close(), 1)
        with contextlib.suppress(BaseException):
            await bot.http.close()
        for shard in bot.shards.values():
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(shard._parent.ws.close(), 1)
        await server.runner.cleanup()
        logging.disable(logging.NOTSET)
