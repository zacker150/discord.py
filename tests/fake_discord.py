"""Discord's side of a connection, for tests that drive a real bot.

FakeBot is a real Bot that gets gateway events by hand. Tests that depend on the order of events within
one iteration of the event loop use it. FakeDiscord is a server on 127.0.0.1 that a bot logs in to.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import itertools
import json
import types

from aiohttp import web

import discord
from discord.ext import commands

GUILD, OTHER_GUILD = 10, 11
CATEGORY_A, CATEGORY_B, CHANNEL, THREAD = 20, 21, 22, 23
LOW_ROLE, HIGH_ROLE = 101, 102
NOW = 1_700_000_000.0  # the time messages are sent, unless a test says otherwise
_serial = itertools.count(1)


def snowflake(at: float = NOW) -> str:
    time = datetime.datetime.fromtimestamp(at, datetime.timezone.utc)
    return str(discord.utils.time_snowflake(time) + next(_serial))


def seconds(source) -> int:
    """When a message or interaction was sent, in seconds after NOW."""
    return int(source.created_at.timestamp() - NOW)


def user_data(id):
    return {'id': str(id), 'username': f'user{id}', 'discriminator': '0', 'avatar': None, 'global_name': None}


def member_data(id, roles=()):
    roles = [str(role) for role in roles]
    return {'user': user_data(id), 'roles': roles, 'joined_at': None, 'deaf': False, 'mute': False, 'flags': 0}


def role_data(id, position):
    return {
        'id': str(id),
        'name': f'role{id}',
        'position': position,
        'permissions': '0',
        'color': 0,
        'colors': {'primary_color': 0},
        'hoist': False,
        'managed': False,
        'mentionable': False,
        'flags': 0,
    }


def channel_data(id=CHANNEL, *, type=0, parent=CATEGORY_A):
    return {
        'id': str(id),
        'type': type,
        'name': f'channel{id}',
        'position': 0,
        'parent_id': parent and str(parent),
        'permission_overwrites': [],
        'nsfw': False,
    }


def guild_data(id=GUILD, roles=None):
    """A guild with the members 1 to 60. `roles` maps some of them to their roles."""
    roles = roles or {}
    main = id == GUILD
    thread = {
        'id': str(THREAD),
        'type': 11,
        'name': 'thread',
        'parent_id': str(CHANNEL),
        'owner_id': '1',
        'message_count': 0,
        'member_count': 1,
        'rate_limit_per_user': 0,
        'thread_metadata': {
            'archived': False,
            'auto_archive_duration': 60,
            'archive_timestamp': '2023-11-14T22:13:20+00:00',
            'locked': False,
        },
    }
    return {
        'id': str(id),
        'name': 'guild',
        'member_count': 60,
        'roles': [role_data(id, 0), role_data(LOW_ROLE, 1), role_data(HIGH_ROLE, 2)],
        'emojis': [],
        'stickers': [],
        'features': [],
        'voice_states': [],
        'presences': [],
        'members': [member_data(user, roles.get(user, ())) for user in range(1, 61)],
        'owner_id': '1',
        'verification_level': 0,
        'default_message_notifications': 0,
        'explicit_content_filter': 0,
        'mfa_level': 0,
        'premium_tier': 0,
        'nsfw_level': 0,
        'system_channel_flags': 0,
        'preferred_locale': 'en-US',
        'afk_timeout': 0,
        'large': False,
        'channels': [
            channel_data(CATEGORY_A, type=4, parent=None),
            channel_data(CATEGORY_B, type=4, parent=None),
            channel_data(),
        ]
        if main
        else [channel_data(id + 1000, parent=None)],
        'threads': [thread] if main else [],
    }


def message_data(content, author, *, at=NOW, guild=GUILD, channel=CHANNEL):
    return {
        'id': snowflake(at),
        'channel_id': str(channel if guild == GUILD else guild + 1000),
        'guild_id': str(guild),
        'author': user_data(author),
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


def slash_data(name, author, *, at=NOW, target=None):
    """An interaction with a slash command, 'group child' for a subcommand, or with a user menu that has a target."""
    name, _, child = name.partition(' ')
    data = {'id': '1', 'type': 1, 'name': name, 'options': [{'name': child, 'type': 1, 'options': []}] if child else []}
    if target is not None:
        data = {'id': '1', 'type': 2, 'name': name, 'target_id': str(target)}
        data['resolved'] = {'users': {str(target): user_data(target)}}
    return {
        'id': snowflake(at),
        'application_id': '1',
        'type': 2,
        'token': 'token',
        'version': 1,
        'guild_id': str(GUILD),
        'channel_id': str(CHANNEL),
        'channel': {**channel_data(), 'permissions': '0'},
        'member': {**member_data(author), 'permissions': '0'},
        'app_permissions': '0',
        'locale': 'en-US',
        'entitlements': [],
        'authorizing_integration_owners': {},
        'context': 0,
        'attachment_size_limit': 0,
        'data': data,
    }


class FakeBot(commands.Bot):
    """Users are numbers. An invocation is named after the user who made it."""

    def __init__(self):
        super().__init__('!', intents=discord.Intents.all(), help_command=None)
        self.errors = []  # (user, error)
        self.running = set()  # users whose command is inside of body()
        self.most = 0  # the most that ever ran at once
        self.order = []  # users in the order their commands started
        self.tasks = {}  # user -> task of the latest command, see remember_tasks
        self._gates = {}
        self._finishing = False  # see finish_all

    @classmethod
    async def create(cls, roles=None):
        bot = cls()
        await bot._async_setup_hook()
        state = bot._connection
        state.user = discord.ClientUser(state=state, data=user_data(999))
        for guild in (GUILD, OTHER_GUILD):
            state._add_guild_from_data(guild_data(guild, roles))
        return bot

    async def on_command_error(self, ctx, error):
        self.errors.append((ctx.author.id, error))

    @property
    def error_types(self):
        return [type(error) for _, error in self.errors]

    async def body(self, ctx):
        """A command that runs until finish() is called."""
        user = ctx.author.id
        self.running.add(user)
        self.order.append(user)
        self.most = max(self.most, len(self.running))
        try:
            if not self._finishing:
                await self._gates.setdefault(user, asyncio.Event()).wait()
        finally:
            self.running.discard(user)
            self._gates.pop(user, None)

    def finish(self, user):
        self._gates[user].set()

    def finish_all(self):
        """End the commands that are inside of body(), and let those that get there later end at once."""
        self._finishing = True
        for gate in self._gates.values():
            gate.set()

    def remember_tasks(self, command):
        def check(ctx):
            self.tasks[ctx.author.id] = asyncio.current_task()
            return True

        command.add_check(check)

    # Each of these delivers one gateway event

    def message(self, content, author, **kwargs):
        self._connection.parse_message_create(message_data(content, author, **kwargs))

    def slash(self, name, author, **kwargs):
        self._connection.parse_interaction_create(slash_data(name, author, **kwargs))

    def change_roles(self, author, roles):
        self._connection.parse_guild_member_update({**member_data(author, roles), 'guild_id': str(GUILD)})

    def move_channel(self, category):
        self._connection.parse_channel_update({**channel_data(parent=category), 'guild_id': str(GUILD)})

    def delete_channel(self):
        self._connection.parse_channel_delete({**channel_data(), 'guild_id': str(GUILD)})


def json_response(data, status=200):
    # The library compares the whole header, so it must not have a charset. web.json_response would add one
    return web.Response(body=json.dumps(data).encode(), status=status, content_type='application/json')


async def settle():
    """Let every task run until it waits for something that the test controls."""
    for _ in range(50):
        await asyncio.sleep(0)


class FakeDiscord:
    """The part of Discord's HTTP API and gateway that a bot needs to get commands and to answer them.

    Each token is a bot user of its own.
    """

    def __init__(self):
        self.replies = {}  # token -> texts that the bot sent
        self.synced = {}  # token -> names of its application commands
        self.unexpected = []  # requests that are not supported here
        self._sockets = {}
        self._users = {}
        self._tokens = {}  # interaction ID -> token of the bot that got it

    @classmethod
    @contextlib.asynccontextmanager
    async def run(cls, monkeypatch):
        self = cls()
        app = web.Application()
        app.router.add_get('/gateway/', self._gateway)
        app.router.add_get('/api/users/@me', self._me)
        app.router.add_get('/api/oauth2/applications/@me', self._application)
        app.router.add_get('/api/applications/@me', self._application)
        app.router.add_put('/api/applications/{application}/commands', self._sync)
        app.router.add_post('/api/channels/{channel}/messages', self._message)
        app.router.add_post('/api/interactions/{interaction}/{token}/callback', self._callback)
        app.router.add_route('*', '/{path:.*}', self._other)
        runner = web.AppRunner(app, shutdown_timeout=1)
        await runner.setup()
        try:
            site = web.TCPSite(runner, '127.0.0.1', 0)
            await site.start()
            host = '127.0.0.1:%d' % runner.addresses[0][1]
            self._gateway_url = discord.gateway.yarl.URL(f'ws://{host}/gateway/')
            monkeypatch.setattr(discord.http.Route, 'BASE', f'http://{host}/api')
            monkeypatch.setattr(discord.gateway.DiscordWebSocket, 'DEFAULT_GATEWAY', self._gateway_url)
            yield self
        finally:
            await runner.cleanup()
        assert self.unexpected == []

    @contextlib.asynccontextmanager
    async def connected(self, bot, token='bot'):
        """Log the bot in, and close it afterwards."""
        self.replies[token] = []
        running = asyncio.create_task(bot.start(token))
        ready = asyncio.create_task(self._until(lambda: token in self._sockets and bot.is_ready()))
        try:
            await asyncio.wait({running, ready}, return_when=asyncio.FIRST_COMPLETED)
            if running.done():
                await running
            await ready
            yield types.SimpleNamespace(
                message=lambda *args, **kwargs: self._send(token, 'MESSAGE_CREATE', message_data(*args, **kwargs)),
                slash=lambda *args, **kwargs: self._send(token, 'INTERACTION_CREATE', slash_data(*args, **kwargs)),
                change_roles=lambda user, roles: self._send(
                    token, 'GUILD_MEMBER_UPDATE', {**member_data(user, roles), 'guild_id': str(GUILD)}
                ),
                replies=self.replies[token],
                replied=lambda *texts: self._replied(token, texts),
            )
        finally:
            ready.cancel()
            await bot.close()
            await asyncio.gather(running, ready, return_exceptions=True)

    async def _until(self, condition):
        async def wait():
            while not condition():
                await asyncio.sleep(0.005)

        await asyncio.wait_for(wait(), 10)

    async def _replied(self, token, texts):
        """Wait until the bot has sent as many replies as `texts`, and compare them. Then forget them."""
        replies = self.replies[token]
        with contextlib.suppress(asyncio.TimeoutError):
            await self._until(lambda: len(replies) >= len(texts))
        assert replies == list(texts)
        replies.clear()

    async def _send(self, token, event, data):
        socket = self._sockets[token]
        if event == 'INTERACTION_CREATE':
            self._tokens[data['id']] = token
        socket.sequence += 1
        await socket.send_str(json.dumps({'op': 0, 't': event, 's': socket.sequence, 'd': data}))

    # The gateway

    async def _gateway(self, request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        socket.sequence = 0
        await socket.send_str(json.dumps({'op': 10, 'd': {'heartbeat_interval': 40000}, 's': None, 't': None}))
        async for message in socket:
            payload = json.loads(message.data)
            if payload['op'] == 1:
                await socket.send_str(json.dumps({'op': 11, 'd': None, 's': None, 't': None}))
            elif payload['op'] == 2:
                token = payload['d']['token']
                self._sockets[token] = socket
                ready = {
                    'v': 10,
                    'user': self._user(token),
                    'guilds': [{'id': str(GUILD), 'unavailable': True}],
                    'session_id': token,
                    'resume_gateway_url': str(self._gateway_url),
                    'application': {'id': '1', 'flags': 0},
                }
                await self._send(token, 'READY', ready)
                await self._send(token, 'GUILD_CREATE', guild_data())
        return socket

    # The HTTP API

    def _user(self, token):
        return self._users.setdefault(token, {**user_data(900 + len(self._users)), 'bot': True})

    def _token(self, request):
        return request.headers['Authorization'].partition(' ')[2]

    async def _me(self, request):
        return json_response(self._user(self._token(request)))

    async def _application(self, request):
        user = self._user(self._token(request))
        application = {
            'id': '1',
            'name': 'application',
            'description': '',
            'icon': None,
            'summary': '',
            'verify_key': '',
            'flags': 0,
            'bot_public': True,
            'bot_require_code_grant': False,
            'owner': user,
        }
        return json_response(application)

    async def _sync(self, request):
        payload = await request.json()
        self.synced[self._token(request)] = sorted(command['name'] for command in payload)
        return json_response(
            [
                {'default_member_permissions': None, **command, 'id': snowflake(), 'application_id': '1', 'version': '1'}
                for command in payload
            ]
        )

    def _reply(self, token, content):
        self.replies[token].append(content)
        return {**message_data(content, 1), 'author': self._user(token)}

    async def _message(self, request):
        return json_response(self._reply(self._token(request), (await request.json())['content']))

    async def _callback(self, request):
        payload = await request.json()
        interaction = request.match_info['interaction']
        message = self._reply(self._tokens[interaction], payload['data']['content'])
        return json_response(
            {
                'interaction': {
                    'id': interaction,
                    'type': 2,
                    'response_message_id': message['id'],
                    'response_message_loading': False,
                    'response_message_ephemeral': False,
                },
                'resource': {'type': payload['type'], 'message': message},
            }
        )

    async def _other(self, request):
        self.unexpected.append(f'{request.method} {request.path}')
        return json_response({'message': 'Not Found', 'code': 0}, status=404)
