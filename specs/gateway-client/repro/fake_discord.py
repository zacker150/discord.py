"""A small stand-in for Discord on 127.0.0.1, and a real ``discord.Client`` pointed at it.

Only the network peer is fake. REST answers the two calls that ``Client.login`` makes.
The gateway has two paths: ``/gw`` is the default gateway, ``/resume`` is the resume URL that READY hands out.
"""

import asyncio
import json
import logging

import yarl
from aiohttp import web

import discord
from discord.gateway import DiscordWebSocket
from discord.http import Route

DISPATCH, HEARTBEAT, IDENTIFY, RESUME, RECONNECT, INVALID, HELLO, ACK = 0, 1, 2, 6, 7, 9, 10, 11

logging.getLogger('discord').addHandler(logging.NullHandler())
logging.getLogger('discord').propagate = False


def json_answer(data):
    # The library only parses bodies whose type is exactly this, without a charset
    return web.Response(body=json.dumps(data).encode(), headers={'Content-Type': 'application/json'})


class Connection:
    """The server's end of one gateway connection."""

    def __init__(self, number, request, ws):
        self.number = number  # 1 for the first connection
        self.path = request.path
        self.query = dict(request.query)
        self.ws = ws
        self.received = []

    def ops(self, op):
        return [m['d'] for m in self.received if m['op'] == op]

    async def send(self, op, d=None, *, t=None, s=None):
        await self.ws.send_str(json.dumps({'op': op, 'd': d, 't': t, 's': s}))

    async def hello(self, interval=41.25):
        await self.send(HELLO, {'heartbeat_interval': interval * 1000})

    async def read(self, op):
        """The next message with this op code."""
        async for msg in self.ws:
            message = json.loads(msg.data)
            self.received.append(message)
            if message['op'] == HEARTBEAT:
                await self.send(ACK)
            if message['op'] == op:
                return message['d']
        await asyncio.sleep(3600)

    async def read_forever(self):
        await self.read(None)

    async def ready(self, server):
        await self.send(DISPATCH, server.ready_payload(), t='READY', s=1)


class FakeDiscord:
    def __init__(self, on_connection):
        self.on_connection = on_connection
        self.connections = []
        self.errors = []  # what on_connection raised
        self.resume_status = None  # an HTTP status to refuse /resume with; 0 hangs up without an answer

    def ready_payload(self):
        return {
            'v': 10,
            'user': {'id': '1', 'username': 'bot', 'discriminator': '0', 'avatar': None},
            'guilds': [],
            'shard': [0, 1],
            'session_id': f'session-{len(self.connections)}',
            'resume_gateway_url': self.url('/resume'),
            'application': {'id': '1', 'flags': 0},
        }

    def url(self, path, scheme='ws'):
        return f'{scheme}://127.0.0.1:{self.port}{path}'

    async def _me(self, request):
        return json_answer({'id': '1', 'username': 'bot', 'discriminator': '0', 'avatar': None})

    async def _application(self, request):
        return json_answer(
            {
                'id': '1',
                'name': 'bot',
                'description': '',
                'icon': None,
                'rpc_origins': [],
                'bot_public': True,
                'bot_require_code_grant': False,
                'verify_key': '',
                'owner': {'id': '2', 'username': 'owner', 'discriminator': '0', 'avatar': None},
            }
        )

    async def _gateway(self, request):
        if request.path == '/resume' and self.resume_status is not None:
            if self.resume_status == 0:
                request.transport.close()
            return web.Response(status=self.resume_status or 500)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        connection = Connection(len(self.connections) + 1, request, ws)
        self.connections.append(connection)
        try:
            await self.on_connection(self, connection)
        except (ConnectionError, asyncio.CancelledError):
            pass
        except Exception as exc:
            self.errors.append(exc)
            raise
        return ws

    async def __aenter__(self):
        app = web.Application()
        app.router.add_get('/api/users/@me', self._me)
        app.router.add_get('/api/oauth2/applications/@me', self._application)
        app.router.add_get('/gw', self._gateway)
        app.router.add_get('/resume', self._gateway)
        self.runner = web.AppRunner(app, shutdown_timeout=0.1)
        await self.runner.setup()
        site = web.TCPSite(self.runner, '127.0.0.1', 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        Route.BASE = self.url('/api', 'http')
        DiscordWebSocket.DEFAULT_GATEWAY = yarl.URL(self.url('/gw'))
        return self

    async def __aexit__(self, exc_type, *_):
        await self.runner.cleanup()
        if self.errors and exc_type is None:
            raise self.errors[0]


class NoWaitClient(discord.Client):
    """Skips the 5 second pause before IDENTIFY, through the public hook."""

    async def before_identify_hook(self, shard_id, *, initial=False):
        pass


def make_client(cls=NoWaitClient, **options):
    options.setdefault('guild_ready_timeout', 0.05)
    client = cls(intents=discord.Intents.none(), **options)
    client.dials = []
    ws_connect = client.http.ws_connect

    async def logged(url, **kwargs):
        client.dials.append(yarl.URL(url))
        return await ws_connect(url, **kwargs)

    client.http.ws_connect = logged
    return client


async def until(condition, timeout=5.0):
    """Wait for ``condition()``. Returns whether it came true in time."""
    end = asyncio.get_running_loop().time() + timeout
    while not condition():
        if asyncio.get_running_loop().time() > end:
            return False
        await asyncio.sleep(0.01)
    return True


async def reached(condition, what, timeout=5.0):
    """Like ``until``, for what a case needs to happen before it can say anything."""
    if not await until(condition, timeout):
        raise AssertionError(f'The client was never {what}')


def verdict(bug, correct, evidence):
    """What a case returns. If neither or both of the two are true, something else went wrong."""
    if bool(bug) == bool(correct):
        raise AssertionError(f'Neither the bug nor the correct behavior: {evidence}')
    return bool(bug), evidence


async def outcome(task, timeout=3.0):
    """How a task ended: 'running', 'returned', or the exception."""
    done, _ = await asyncio.wait([task], timeout=timeout)
    if not done:
        return 'running'
    if task.cancelled():
        return 'cancelled'
    exc = task.exception()
    return 'returned' if exc is None else f'{type(exc).__name__}: {exc}'
