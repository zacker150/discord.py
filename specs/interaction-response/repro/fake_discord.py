"""A stand-in for the network and the clock. Everything else in the repros is the real library.

FakeDiscord plays the aiohttp session and applies Discord's rules for one interaction:
  * exactly one initial response is accepted, within 3 seconds; a second one gets 400 / code 40060
  * follow-ups need an accepted initial response and work for 15 minutes
  * the first follow-up after a defer is private exactly if the defer was; every other message has its own flag
FakeClockLoop never sleeps: when nothing is ready to run, it jumps to the next timer. time.monotonic() follows it.
"""

import asyncio
import json
import os
import sys
import time
from unittest import mock

import aiohttp

# DISCORD_PY names another checkout to test, e.g. one with the proposed fixes.
sys.path.insert(0, os.environ.get('DISCORD_PY') or os.path.join(os.path.dirname(__file__), '..', '..', '..'))

import discord  # noqa: E402
from discord.ext import commands  # noqa: E402
from discord.webhook.async_ import AsyncWebhookAdapter, async_context  # noqa: E402

APP_ID, CHANNEL_ID, GUILD_ID, USER_ID = 11, 22, 33, 44
USER = {'id': str(USER_ID), 'username': 'u', 'discriminator': '0', 'avatar': None, 'global_name': None}


real_monotonic = time.monotonic


class FakeClockLoop(asyncio.SelectorEventLoop):
    skipped = 0.0

    def time(self):
        return real_monotonic() + self.skipped

    def _run_once(self):
        if not self._ready and not self._stopping:
            timers = [timer._when for timer in self._scheduled if not timer._cancelled]
            if not timers:
                raise RuntimeError('every task waits forever')
            self.skipped += max(0.0, min(timers) - self.time())
        super()._run_once()


class Reply:
    reason = ''

    def __init__(self, status, body):
        self.status, self.body = status, body
        self.headers = {'content-type': 'application/json'}

    async def text(self, encoding='utf-8'):
        return self.body if isinstance(self.body, str) else json.dumps(self.body)


class FakeDiscord:
    """`faults` holds one entry per request, in order; missing entries mean 'ok'.

    lost_502         Discord does the work, but the reply is a 502
    lost_disconnect  Discord does the work, but the connection drops before the reply
    lost_hang        Discord does the work, but the reply never arrives
    drop_502         Discord never sees the request; the reply is a 502
    invalid          Discord refuses the request: 400 / code 50035
    limited          Discord does the work; the reply says that the rate limit is used up for one second
    not_json         Discord does the work; the reply says that it is JSON, but is not

    `late_code` is what Discord answers to a second initial response after 3 seconds. The real answer is not known.
    """

    def __init__(self, faults=(), late_code=40060):
        self.faults = list(faults)
        self.late_code = late_code
        self.accepted = None  # type of the accepted initial response
        self.pending = None  # flags of an accepted defer that no follow-up has used yet
        self.visible = []  # messages the user can see
        self.public = []  # those that everybody can see
        self.uploads = []  # contents of uploaded files
        self.log = []  # (request, status)
        self.started = asyncio.get_running_loop().time()

    @property
    def thinking(self):
        return self.accepted == 5 and not self.visible

    def request(self, method, url, *, data=None, **kwargs):
        return _Request(self, method, str(url), data)

    def message(self, data, *, followup=False):
        content, flags = data.get('content'), data.get('flags', 0)
        if followup and self.pending is not None:
            flags, self.pending = self.pending, None
        self.visible.append(content)
        if not flags & 64:
            self.public.append(content)
        return {
            'id': str(1000 + len(self.visible)),
            'type': 0,
            'content': content or '',
            'channel_id': str(CHANNEL_ID),
            'author': USER,
            'attachments': [],
            'embeds': [],
            'mentions': [],
            'mention_roles': [],
            'pinned': False,
            'mention_everyone': False,
            'tts': False,
            'timestamp': '2026-01-01T00:00:00+00:00',
            'edited_timestamp': None,
            'flags': flags,
            'components': [],
        }

    def read(self, data):
        if not isinstance(data, aiohttp.FormData):
            return json.loads(data) if data else {}
        payload = {}
        for options, _, value in data._fields:
            if options['name'] == 'payload_json':
                payload = json.loads(value)
            else:
                self.uploads.append(value.read())
        return payload

    def handle(self, method, url, data):
        age = asyncio.get_running_loop().time() - self.started
        payload = self.read(data)
        if url.endswith('/callback'):
            if self.accepted is not None and (age <= 3 or self.late_code == 40060):
                return 'callback', 400, {'code': 40060, 'message': 'Interaction has already been acknowledged.'}
            if age > 3:
                return 'callback', 404, {'code': 10062, 'message': 'Unknown interaction'}
            self.accepted = payload['type']
            body = {'interaction': {'id': '1', 'type': 2}}
            if self.accepted == 4:
                body['resource'] = {'type': 4, 'message': self.message(payload['data'])}
            elif self.accepted == 5:
                self.pending = (payload.get('data') or {}).get('flags', 0)
            return 'callback', 200, body
        if self.accepted is None or age > 15 * 60:
            return 'followup', 404, {'code': 10015, 'message': 'Unknown Webhook'}
        if method == 'GET':
            return 'get', 404, {'code': 10008, 'message': 'Unknown Message'}
        if method == 'DELETE':
            self.visible and self.visible.pop(0)
            return 'delete', 204, None
        return 'followup', 200, self.message(payload, followup=True)


class _Request:
    def __init__(self, server, *args):
        self.server, self.args = server, args

    async def __aenter__(self):
        await asyncio.sleep(0.05)
        fault = self.server.faults.pop(0) if self.server.faults else 'ok'
        if fault == 'drop_502':
            kind, status, body = 'dropped', 502, {}
        elif fault == 'invalid':
            kind, status, body = 'callback', 400, {'code': 50035, 'message': 'Invalid Form Body'}
        else:
            kind, status, body = self.server.handle(*self.args)
        self.server.log.append((kind, status))
        await asyncio.sleep(0.05)
        if fault == 'lost_502':
            return Reply(502, {})
        if fault == 'lost_disconnect':
            raise aiohttp.ServerDisconnectedError()
        if fault == 'lost_hang':
            await asyncio.get_running_loop().create_future()
        reply = Reply(status, '{' if fault == 'not_json' else body)
        if fault == 'limited':
            reply.headers.update({'X-Ratelimit-Remaining': '0', 'X-Ratelimit-Reset-After': '1'})
        return reply

    async def __aexit__(self, *exc):
        pass


def make_bot(server):
    async_context.set(AsyncWebhookAdapter())  # no locks left from an earlier scenario
    bot = commands.Bot(command_prefix='!', intents=discord.Intents.none())
    bot.loop = asyncio.get_running_loop()
    bot.http._HTTPClient__session = server
    bot._connection.user = discord.ClientUser(state=bot._connection, data=USER)
    return bot


def make_interaction(bot, name='go', type=1):
    now = discord.utils.time_snowflake(discord.utils.utcnow())
    data = {'id': '1', 'name': name, 'type': type, 'options': []}
    if type == 2:
        member = {'roles': [], 'joined_at': None, 'deaf': False, 'mute': False, 'flags': 0, 'permissions': '0'}
        data.update(target_id=str(USER_ID), resolved={'users': {str(USER_ID): USER}, 'members': {str(USER_ID): member}})
    return discord.Interaction(
        data={
            'id': str(now),
            'application_id': str(APP_ID),
            'token': 'tok',
            'version': 1,
            'type': 2,
            'attachment_size_limit': 0,
            'data': data,
            'guild_id': str(GUILD_ID),
            'channel': {'id': str(CHANNEL_ID), 'type': 0, 'name': 'c', 'position': 0},
            'member': {
                'user': USER,
                'roles': [],
                'joined_at': None,
                'deaf': False,
                'mute': False,
                'permissions': '0',
                'flags': 0,
            },
        },
        state=bot._connection,
    )


def deliver_again(interaction, name='go'):
    """The same event, delivered a second time: a new object with the same id."""
    twin = make_interaction(interaction.client, name)
    twin.id = interaction.id
    return twin


async def make_context(server):
    bot = make_bot(server)

    @bot.hybrid_command()
    async def go(ctx):
        pass

    return await bot.get_context(make_interaction(bot))


async def outcome(coro):
    """What the caller of `coro` sees: 'returned' or the exception."""
    try:
        await coro
    except Exception as e:
        return e
    return 'returned'


async def dispatch(bot, interaction):
    """Runs the command as the gateway would; returns exceptions nobody handled."""
    unhandled = []
    before = asyncio.all_tasks()
    bot.tree._from_interaction(interaction)
    while tasks := asyncio.all_tasks() - before:
        unhandled += [r for r in await asyncio.gather(*tasks, return_exceptions=True) if isinstance(r, BaseException)]
    return unhandled


def code(e):
    return getattr(e, 'code', None)


def run(main):
    loop = FakeClockLoop()
    asyncio.set_event_loop(loop)
    try:
        with mock.patch('time.monotonic', loop.time):
            return loop.run_until_complete(main)
    finally:
        loop.close()
