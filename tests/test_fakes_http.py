"""Regression examples, including the real clients against loopback and memory."""

import asyncio
import errno
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
import time
from decimal import ROUND_HALF_UP, ROUND_FLOOR, Decimal
from typing import Any
from unittest.mock import patch

import aiohttp
import discord
import pytest
from discord.http import HTTPClient, Route

from fakes import clock, payloads
from fakes.gateway import Gateway, Server
from fakes.interactions import Interactions
from fakes.messages import Ids
from fakes.http import AGENT, JSON, MIB, Bucket, FakeSession, FakeSyncSession, Fault, Limits, Rest, memory, server

NOW = 1700000000
HOOK = '/webhooks/1/hook'
CHANNEL = '/channels/2/messages'
UA = {'User-Agent': AGENT}
AUTH = {**UA, 'Authorization': 'Bot bot'}


def call(rest, path=HOOK, method='GET', body=None, headers=AUTH, at: Any = NOW, **kwargs):
    return rest.handle(method, path, kwargs.pop('query', {}), body, lambda: at, headers=headers, **kwargs)


def test_login():
    with Rest(agent='strict', bots={'bot': '42', 'alt': '77'}) as rest:
        rest.expect(401, 401, 401, 401, 403)
        for path in ('/users/@me', '/applications/@me', '/gateway/bot'):
            assert call(rest, path, headers=UA)[0] == 401
        assert call(rest, '/users/@me', headers={**UA, 'Authorization': 'bot'})[0] == 401
        assert call(rest, '/gateway', headers={})[2]['code'] == 40333
        assert call(rest, '/gateway', headers=UA)[2] == {'url': 'wss://gateway.invalid/'}
        assert call(rest, '/gateway/bot')[2] == dict(
            url='wss://gateway.invalid/',
            shards=1,
            session_start_limit=dict(total=1000, remaining=1000, reset_after=86400000, max_concurrency=1),
        )
        rest.session_start.update(total=31, remaining=11, reset_after=1234, max_concurrency=4)
        rest.shards = 7
        metadata = call(rest, '/gateway/bot')[2]
        assert metadata == dict(
            url='wss://gateway.invalid/',
            shards=7,
            session_start_limit=dict(total=31, remaining=11, reset_after=1234, max_concurrency=4),
        )
        metadata['session_start_limit'].clear()
        assert rest.session_start['max_concurrency'] == 4
        for path, kind in (
            ('/users/@me', 'user'),
            ('/applications/@me', 'application'),
            ('/oauth2/applications/@me', 'application'),
        ):
            for prefix in ('/api', '/api/v6', '/api/v7', '/api/v8', '/api/v9', '/api/v10'):
                data = call(rest, prefix + path)[2]
                payloads.validate(kind, data)
                assert data['id'] == '42'
        assert call(rest, '/users/@me', headers={**UA, 'Authorization': 'Bot alt'})[2]['id'] == '77'
        for version in (3, 4, 5, 11):
            rest.expect(400)
            assert call(rest, f'/api/v{version}/gateway')[2]['code'] == 50041
        rest.expect(405)
        assert call(rest, '/gateway', 'PATCH')[0] == 405
    with pytest.raises(AssertionError, match='GET /missing'):
        with Rest() as rest:
            call(rest, '/missing')
    with pytest.raises(AssertionError, match='Missing client errors'):
        with Rest() as rest:
            rest.expect(400)


class Echo:
    def handle(self, method, path, query, body, now, files=None):
        return 200, {'X-Reply': 'yes'}, [method, path, dict(query), body, now()]


def test_global_and_mounts():
    with Rest(limits=Limits()) as rest:
        rest.mount(Echo(), ('POST', '/interactions/.+/callback'))
        rest.mount(Echo(), ('POST', '/webhooks/99/.+'), interaction=True)
        for _ in range(50):
            assert call(rest, '/gateway', headers=UA)[0] == 200
        for path in ('/interactions/1/x/callback', '/webhooks/99/abc'):
            status, h, data = call(rest, path, 'POST', {}, UA)
            assert (status, h['X-Reply'], data) == (200, 'yes', ['POST', path, {}, {}, NOW])
        assert call(rest, '/gateway', headers=UA)[1]['X-RateLimit-Global'] == 'true'
        assert call(rest, '/gateway', headers=UA, ip='other')[0] == 200
        assert call(rest, '/users/@me')[0] == 200
        for _ in range(49):
            assert call(rest, '/gateway/bot', ip='other')[0] == 200
        assert call(rest, '/users/@me')[2]['global'] is True
        assert call(rest, '/gateway/bot', at=NOW + 1)[0] == 200


def test_real_invalid_window():
    with Rest() as rest:
        rest.expect(*([401] * 10000))
        for i in range(10000):
            assert call(rest, '/users/@me', headers=UA, at=NOW + i // 20)[0] == 401
        assert call(rest, '/gateway', at=NOW + 599)[1]['Content-Type'] == 'text/html'
        assert call(rest, '/gateway', at=NOW + 599, ip='other')[0] == 200
        assert call(rest, '/gateway', at=NOW + 600)[0] == 200
        assert len(rest.limits.invalid['127.0.0.1']) == 9980


def test_measured_messages():
    """specs/discord-behaviour.md §1. The recorded reset timestamps jitter by up to 2 ms."""
    with Rest() as rest:
        # Use the same 251.684 origin for all rows so the sixth retry is exactly 0.917.
        for ms, left, delta, status in (
            (684, 4, '1.000', 200),
            (738, 3, '1.946', 200),
            (738, 2, '2.946', 200),
            (739, 1, '3.945', 200),
            (756, 0, '4.928', 200),
            (767, 0, '4.917', 429),
            (2053, 0, '4.631', 200),
        ):
            when = NOW + ms / 1000
            result, h, body = call(rest, CHANNEL, 'POST', {'content': 'sample'}, at=when)
            assert result == status
            assert h['X-RateLimit-Remaining'] == str(left)
            assert h['X-RateLimit-Reset-After'] == delta
            assert Decimal(h['X-RateLimit-Reset']) == Decimal(str(when)) + Decimal(delta)
            if status == 429:
                assert h['Retry-After'] == '5' and body['retry_after'] == 0.917
                assert h['X-RateLimit-Scope'] == 'user' and h['Via'] == '1.1 google'
        assert len(rest.messages) == 6
        for left in range(4, -1, -1):
            status, h, _ = call(rest, CHANNEL, 'POST', {'content': 'burst'}, at=NOW + 10)
            assert status == 200 and int(h['X-RateLimit-Remaining']) == left
        assert call(rest, CHANNEL, 'POST', {'content': 'early'}, at=NOW + 10.999)[0] == 429
        assert call(rest, CHANNEL, 'POST', {'content': 'next'}, at=NOW + 11)[0] == 200


def test_measured_retries():
    """specs/discord-behaviour.md §2 and Smaller facts about limits."""
    with Rest() as rest:
        rest.webhook()
        rest.expect(400, 401, 400)
        code, h, _ = call(rest, HOOK, 'POST', query={'wait': 'yes'})
        assert code == 400 and 'X-RateLimit-Bucket' not in h and not rest.limits.windows
        assert call(rest, '/webhooks/1/bad')[1]['X-RateLimit-Remaining'] == '4'
        assert call(rest, HOOK, 'POST', {})[1]['X-RateLimit-Remaining'] == '4'
        message = call(rest, HOOK, 'POST', {'content': 'x'}, query={'wait': '1'})[2]
        path = HOOK + '/messages/' + message['id']
        for left, method, route in [(2, 'GET', path), (1, 'PATCH', path), (0, 'GET', HOOK)]:
            h = call(rest, route, method, {'content': 'edited'})[1]
            assert h['X-RateLimit-Remaining'] == str(left)
        status, h, data = call(rest, path, 'DELETE', at=NOW + 0.305)
        assert status == 429 and h['X-RateLimit-Reset-After'] == '1.695'
        assert h['Retry-After'] == '2' and data['retry_after'] == 0.3
        assert call(rest, path, 'DELETE', at=NOW + 0.4)[0] == 204

        rest.expect(404)
        status, h, _ = call(rest, CHANNEL + '/999', at=NOW + 1)
        assert status == 404 and h['X-RateLimit-Remaining'] == '4'
        rest.mount(Echo(), ('*', '/channels/.+/reactions/.*'))
        reaction = CHANNEL + '/1/reactions/emoji/@me'
        assert call(rest, reaction, 'PUT', at=NOW + 1)[0] == 200
        status, h, data = call(rest, reaction, 'DELETE', at=NOW + 1.173)
        assert status == 429 and h['X-RateLimit-Reset-After'] == '0.077'
        assert h['Retry-After'] == '1' and data['retry_after'] == 0.3


def test_legacy_reset_precision():
    for version in ('/api', '/api/v6', '/api/v7', '/api/v8', '/api/v10'):
        with Rest() as rest:
            rest.webhook()
            h = call(rest, version + HOOK, at=NOW + 0.1)[1]
            if version in ('/api', '/api/v6', '/api/v7'):
                assert h['X-RateLimit-Reset'] == str(NOW + 1) and h['X-RateLimit-Reset-After'] == '1'
            else:
                assert h['X-RateLimit-Reset'] == f'{NOW}.500' and h['X-RateLimit-Reset-After'] == '0.400'


def test_measured_shared():
    """specs/discord-behaviour.md §3. Name and topic changes spend both budgets."""
    limits = Limits()
    limits.bind(Bucket('edit-channel', 10, 10, (2, 600), fixed=True), ('PATCH', '/channels/2'))
    with Rest(limits=limits) as rest:
        rest.mount(Echo(), ('PATCH', '/channels/2'))
        for i in range(10):
            status, h, body = call(rest, '/channels/2', 'PATCH', {'topic' if i >= 2 else 'name': str(i)}, at=NOW + i * 0.15)
            assert h['X-RateLimit-Remaining'] == str(9 - i)
            if i < 2:
                assert status == 200
            else:
                assert status == 429 and h['X-RateLimit-Scope'] == 'shared'
                assert body['retry_after'] == 600 - i * 0.15
                if i == 2:
                    assert h['X-RateLimit-Reset-After'] == '9.700' and h['Retry-After'] == '10'


def test_measured_fixed_and_commands():
    with Rest() as rest:
        for i in (0, 1):
            h = call(rest, '/gateway/bot', at=NOW + i)[1]
            assert h['X-RateLimit-Reset'] == f'{NOW + 5}.000'
            assert h['X-RateLimit-Remaining'] == str(1 - i)
        assert call(rest, '/gateway/bot', at=NOW + 2)[0] == 429
        assert call(rest, '/gateway/bot', at=NOW + 5)[0] == 200
        path = '/applications/1/guilds/2/commands'
        rest.mount(Echo(), ('*', path + '.*'))
        for method, suffix in [('POST', ''), ('PATCH', '/1'), ('DELETE', '/1')]:
            assert call(rest, path + suffix, method, at=NOW + 5)[1]['X-RateLimit-Reset-After'] == '4.000'
        for _ in range(2):
            assert call(rest, path, 'PUT', [], at=NOW + 5)[0] == 200
        status, h, data = call(rest, path, 'PUT', [], at=NOW + 5)
        assert status == 429 and h['Retry-After'] == '60' and data['retry_after'] == 30


def test_channel_file_replacement():
    """specs/discord-behaviour.md, REST. Only the channel route was measured."""
    with Rest() as rest:
        msg = call(rest, CHANNEL, 'POST', {}, files={'0': ('one.txt', b'one')})[2]
        path = CHANNEL + '/' + msg['id']
        edit = call(rest, path, 'PATCH', {}, files={'0': ('two.txt', b'two')})[2]
        assert [a['filename'] for a in edit['attachments']] == ['two.txt']
        assert call(rest, path, 'PATCH', {'content': 'text'})[2]['attachments'] == edit['attachments']


def test_shared():
    limits = Limits(via=None)
    limits.bind(Bucket('shared', 10, 64.57, (1, 1336.57), fixed=True), ('*', r'/guilds/\d+/.*'))
    with Rest(limits=limits, bots={'bot': '1', 'alt': '2'}) as rest:
        rest.mount(Echo(), ('*', r'/guilds/.*'), auth=True)
        assert call(rest, '/guilds/1/a')[0] == 200
        status, h, data = call(rest, '/guilds/1/b', 'POST', headers={**UA, 'Authorization': 'Bot alt'})
        assert status == 429
        assert dict(h) == {
            'Content-Type': JSON,
            'X-RateLimit-Limit': '10',
            'X-RateLimit-Bucket': 'shared',
            'X-RateLimit-Scope': 'shared',
            'X-RateLimit-Remaining': '9',
            'X-RateLimit-Reset-After': '64.570',
            'X-RateLimit-Reset': '1700000064.570',
            'Retry-After': '65',
        }
        assert data['retry_after'] == 1336.57 and data['global'] is False
        assert not rest.limits.invalid['127.0.0.1']
        assert call(rest, '/guilds/2/b')[0] == 200
        assert call(rest, '/guilds/1/a', at=NOW + 1336.57)[0] == 200


@pytest.mark.parametrize('with_token', [True, False])
def test_webhook_major(with_token):
    limits = Limits(with_token=with_token, rounding=ROUND_HALF_UP)
    limits.bind(Bucket('H', 1, 0.1234), ('*', '/webhooks/.*'))
    with Rest(limits=limits) as rest:
        rest.mount(Echo(), ('*', '/webhooks/.*'))
        assert call(rest)[1]['X-RateLimit-Reset-After'] == '0.123'
        assert call(rest, HOOK + '/messages/9')[0] == 429
        assert call(rest, '/webhooks/1/different')[0] == (200 if with_token else 429)
        assert call(rest, '/webhooks/2/hook')[0] == 200


def test_webhook_thread():
    with Rest(limits=Limits()) as rest:
        rest.webhook(user=payloads.user(3))
        rest.expect(401, 400)
        assert call(rest, '/webhooks/1/wrong', headers=UA)[2]['code'] == 50027
        assert call(rest, method='PATCH', body={'channel_id': '3'})[2]['code'] == 50035
        assert 'user' not in call(rest, headers=UA)[2]
        assert call(rest, '/webhooks/1', 'PATCH', {'name': 'new', 'channel_id': '4'})[2]['name'] == 'new'
        rest.forums.add('4')
        rest.expect(400, 400)
        assert call(rest, method='POST', body={'content': 'x'})[2]['code'] == 220001
        assert call(rest, method='POST', body={'thread_name': 'test'}, query={'thread_id': '1'})[2]['code'] == 220002
        data = call(rest, method='POST', body={'thread_name': 'topic', 'content': 'x'}, query={'wait': 'true'})[2]
        thread = data['channel_id']
        assert rest.threads[thread] == dict(parent_id='4', name='topic', archived=False)
        rest.threads[thread]['archived'] = True
        assert call(rest, method='POST', body={'content': 'second'}, query={'thread_id': thread})[0] == 204
        assert rest.threads[thread]['archived'] is False
        path = HOOK + '/messages/' + data['id']
        rest.expect(404)
        assert call(rest, path)[2]['code'] == 10008
        assert call(rest, path, query={'thread_id': thread})[2]['author']['username'] == 'new'
        rest.expect(400)
        assert call(rest, method='POST', body={'content': 'x'}, query={'wait': 'TRUE'})[2]['code'] == 50035


def test_channel_lifecycle():
    with Rest(bots={'bot': '1', 'other': '2'}) as rest:
        body = {'content': '<@1> <@&2> @here', 'allowed_mentions': {'parse': []}, 'nonce': 'a', 'enforce_nonce': True}
        data = call(rest, CHANNEL, 'POST', body)[2]
        payloads.validate('message', data)
        assert not data['mentions'] and not data['mention_roles'] and not data['mention_everyone']
        assert call(rest, CHANNEL, 'POST', body, at=NOW + 10)[2] == data
        assert rest.replies['bot'] == [body['content']]
        path = CHANNEL + '/' + data['id']
        other = {**UA, 'Authorization': 'Bot other'}
        rest.expect(403, 403)
        assert call(rest, path, 'PATCH', {}, other)[2]['code'] == 50005
        assert call(rest, path, 'DELETE', headers=other)[2]['code'] == 50013
        edit = call(rest, path, 'PATCH', {'content': '<@!3> <@&4> @everyone'}, at=NOW + 15)[2]
        assert (
            edit['mentions'] == [payloads.rest_user(payloads.user(3))]
            and edit['mention_roles'] == ['4']
            and edit['mention_everyone']
        )
        assert edit['edited_timestamp'] == '2023-11-14T22:13:35+00:00'
        assert call(rest, path, 'DELETE')[::2] == (204, None)
        assert not rest.messages
        rest.expect(404)
        assert call(rest, path)[2]['code'] == 10008


def test_time_of_an_edit():
    """The event of an edit has microseconds. They are cut off in a GET and in the copies of a forwarded message."""
    with Rest(limits=Limits()) as rest:
        sent = call(rest, CHANNEL, 'POST', {'content': 'a'}, at=1798779044.1239)[2]
        path = CHANNEL + '/' + sent['id']
        call(rest, path, 'PATCH', {'content': 'b'}, at=1798779044.219999)
        name, event = rest.store.events[-1]
        assert (name, event['edited_timestamp']) == ('MESSAGE_UPDATE', '2027-01-01T04:50:44.219999+00:00')
        found = call(rest, path)[2]
        assert found['edited_timestamp'] == '2027-01-01T04:50:44.219000+00:00'

        reference = {'type': 1, 'channel_id': 2, 'message_id': sent['id']}
        copy = call(rest, '/channels/3/messages', 'POST', {'message_reference': reference})[2]
        assert rest.store.events[-1] == ('MESSAGE_CREATE', copy)
        payloads.validate('message_create', copy)
        assert copy['message_reference'] == {'type': 1, 'channel_id': '2', 'message_id': sent['id']}
        assert copy['content'] == '' and copy['flags'] == 1 << 14
        (snapshot,) = [item['message'] for item in copy['message_snapshots']]
        assert snapshot == {key: found[key] for key in snapshot} and not {'id', 'author'} & snapshot.keys()
        assert snapshot['timestamp'] == '2027-01-01T04:50:44.123000+00:00'

        call(rest, path, 'DELETE')
        assert call(rest, '/channels/3/messages/' + copy['id'])[2] == copy
        rest.expect(404)
        assert call(rest, CHANNEL, 'POST', {'message_reference': reference})[2]['code'] == 10008


def test_validation():
    with Rest(limits=Limits()) as rest:
        errors = [
            {'content': 'x' * 2001},
            {'tts': 1},
            {'nonce': 'x' * 26},
            {'flags': 32},
            {'flags': 32768, 'content': 'x'},
            {'embeds': [{}] * 11},
            {'embeds': [{'description': 'x' * 4097}]},
            {'embeds': [{'title': 'x' * 257}]},
            {'embeds': [{'description': 'x' * 3001}] * 2},
            {'embeds': [{'fields': [{'name': 'a', 'value': 'v'}] * 26}]},
            {'content': 'x', 'allowed_mentions': {'parse': ['roles'], 'roles': ['1']}},
            {'content': 'x', 'allowed_mentions': {'users': [str(i + 1) for i in range(101)]}},
        ]
        for body in errors:
            rest.expect(400)
            status, _, data = call(rest, CHANNEL, 'POST', body)
            assert status == 400 and data['code'] == 50035 and data['message'] == 'Invalid Form Body'
            error = data['errors']['_errors'][0]
            assert all(isinstance(error[key], str) for key in ('code', 'message'))
        data = call(
            rest, CHANNEL, 'POST', {'content': 'x' * 2000, 'embeds': [{'title': ' x ', 'type': 'video', 'provider': {}}]}
        )[2]
        assert data['embeds'] == [{'title': 'x', 'type': 'rich'}]
        rest.expect(400, 400, 400)
        assert call(rest, CHANNEL, 'POST', {}, size=25 * MIB + 1)[2]['code'] == 40005
        assert call(rest, CHANNEL, 'POST', {}, files={'0': ('x', b'a' * (20 * MIB + 1))})[2]['code'] == 50045
        assert call(rest, CHANNEL, 'POST', {'attachments': [{'id': 9}]})[2]['errors']['attachments']['0']['id']['_errors']


def test_attachments():
    with Rest() as rest:
        rest.webhook()
        body = {'content': 'file', 'attachments': [{'id': 42, 'description': 'sample'}]}
        sent = call(rest, method='POST', body=body, files={'42': ('a.txt', b'abc')}, query={'wait': 'false'})[2]
        assert sent is not None
        attachment = sent['attachments'][0]
        assert attachment['size'] == 3 and attachment['filename'] == 'a.txt' and attachment['description'] == 'sample'
        path = HOOK + '/messages/' + sent['id']
        kept = {'attachments': [{'id': attachment['id']}, {'id': 1}]}
        both = call(rest, path, 'PATCH', kept, files={'1': ('b.txt', b'b')})[2]['attachments']
        assert both[0] == attachment and [a['filename'] for a in both] == ['a.txt', 'b.txt']
        edit = {'attachments': [{'id': attachment['id'], 'description': 'updated', 'is_spoiler': True}, {'id': 1}]}
        attachments = call(rest, path, 'PATCH', edit, files={'1': ('b.txt', b'1')})[2]['attachments']
        assert attachments[0]['flags'] == 8 and attachments[0]['description'] == 'updated' and attachments[1]['size'] == 1
        replaced = call(rest, path, 'PATCH', {}, files={'1': ('c.txt', b'c')})[2]['attachments']
        assert [a['filename'] for a in replaced] == ['c.txt']
        assert not call(rest, path, 'PATCH', {'attachments': []})[2]['attachments']


def client(session: Any):
    http = HTTPClient(asyncio.get_running_loop())
    setattr(http, '_HTTPClient__session', session)
    http.token = 'bot'
    return http


@pytest.mark.asyncio
async def test_real_login_and_mount():
    with Rest(agent='allow') as rest:
        rest.mount(Echo(), ('PUT', '/applications/1/commands'), auth=True)
        async with server(rest):
            async with discord.Client(intents=discord.Intents.none()) as bot:
                await bot.login('bot')
                assert bot.user and bot.user.id == bot.application_id == 1
                result = await bot.http.request(Route('PUT', '/applications/1/commands'), json=[{'name': 'test'}])
                assert result[3] == [{'name': 'test'}]


@pytest.mark.parametrize('shards', [None, 2])
@clock.fake_clock
async def test_client_in_memory(shards):
    """HTTP, gateway and the bot run on one virtual clock."""
    loop = asyncio.get_running_loop()
    channel = payloads.channel(2)
    gw = Gateway(loop.time, [payloads.guild(1, channels=[channel])], bot_id=42)
    gateway = Server(gw)
    rest = Rest(gateways=[gw])
    gateway.link(rest.store)
    intents = discord.Intents(guilds=True, guild_messages=True)
    bot = discord.AutoShardedClient(shard_count=shards, intents=intents) if shards else discord.Client(intents=intents)
    with memory(rest):
        async with gateway.running(bot, memory=True, login=False):
            await asyncio.wait_for(clock.until(bot.is_ready), 600)
            assert loop.time() >= (5 if shards else 2)
            answer = asyncio.create_task(bot.wait_for('message', timeout=3600))
            await clock.settle()
            sent = await bot.get_partial_messageable(2).send('hello')
            assert (await answer).id == sent.id
            with pytest.raises(asyncio.TimeoutError):
                await bot.wait_for('message', timeout=3600)
    await gateway.cleanup()
    assert loop.time() > 3600
    assert {'GET /users/@me', 'POST /channels/2/messages'} <= {f'{r.method} {r.path}' for r in rest.requests}
    with pytest.raises(AssertionError, match='Unused plans'), memory(rest):
        rest.plans.append(Fault(500))


@clock.fake_clock
async def test_delays_and_retry():
    rest = Rest(agent='allow')
    rest.plans.extend([Fault(502, after=True), Fault(delay=0.25, body_delay=0.5)])
    async with FakeSession(rest) as session:
        http = client(session)
        start = time.time()
        result = await http.request(Route('POST', CHANNEL), json={'content': 'once', 'nonce': 'n', 'enforce_nonce': True})
        assert time.time() - start == 1.75 and len(rest.messages) == 1
        assert result['content'] == 'once'
        rest.limits.global_until = time.time() + 2
        assert (await http.request(Route('GET', '/users/@me')))['id'] == '1'
        assert [r.status for r in rest.requests] == [502, 200, 429, 200]
        rest.plans.append(Fault('html'))
        with pytest.raises(discord.HTTPException) as caught:
            await http.request(Route('GET', '/users/@me'))
        assert caught.value.status == 429


@pytest.mark.asyncio
async def test_gates_and_hangs():
    rest = Rest()
    gate = asyncio.Event()
    rest.plans.extend([Fault(gate=gate), Fault(), Fault('hang')])
    async with FakeSession(rest, headers=UA) as session:

        async def get():
            async with session.request('GET', '/gateway') as response:
                return await response.json()

        first = asyncio.create_task(get())
        await asyncio.sleep(0)
        assert (await get())['url'] == 'wss://gateway.invalid/' and not first.done()
        gate.set()
        await first
        hung = asyncio.create_task(get())
        await asyncio.sleep(0)
        assert not hung.done()
        hung.cancel()
        with pytest.raises(asyncio.CancelledError):
            await hung


@pytest.mark.asyncio
@pytest.mark.parametrize('network', [False, True])
async def test_faults(network):
    rest = Rest(limits=Limits())
    rest.webhook()
    async with server(rest) as base:
        async with aiohttp.ClientSession(headers=UA) if network else FakeSession(rest, headers=UA) as session:
            for kind in ('drop', 'reset', ConnectionResetError(errno.ECONNRESET, 'example'), 502, 503):
                for after in (False, True):
                    rest.plans.append(Fault(kind, after=after))
                    before = len(rest.messages)

                    async def post():
                        async with session.request('POST', base + HOOK, json={'content': 'x'}) as response:
                            return response.status

                    if isinstance(kind, int):
                        assert await post() == kind
                    elif kind == 'drop':
                        with pytest.raises(aiohttp.ServerDisconnectedError):
                            await post()
                    else:
                        with pytest.raises(OSError) as reset:
                            await post()
                        assert reset.value.errno == errno.ECONNRESET or getattr(reset.value, 'winerror', None) == 64
                    assert len(rest.messages) == before + after
            rest.plans.extend([Fault('type'), Fault('json'), Fault(body_delay=0.001)])
            async with session.request('GET', base + HOOK) as response:
                assert response.headers['Content-Type'] == 'text/plain'
                with pytest.raises(aiohttp.ContentTypeError):
                    await response.json()
                assert (await response.json(content_type=None))['id'] == '1'
            async with session.request('GET', base + HOOK) as response:
                with pytest.raises(ValueError):
                    await response.json()
            async with session.request('GET', base + HOOK) as response:
                assert (await response.json())['id'] == '1'


@pytest.mark.asyncio
async def test_http_user_agent():
    rest = Rest(agent='strict')
    await client(FakeSession(rest)).request(Route('GET', '/users/@me'))


@pytest.mark.asyncio
async def test_webhook_user_agent():
    rest = Rest(agent='strict')
    rest.webhook()
    session: Any = FakeSession(rest)
    await discord.Webhook.partial(1, 'hook', session=session).send('x')


@pytest.mark.asyncio
async def test_webhook_keeps_the_user_agent_of_its_session():
    rest = Rest()
    rest.webhook()
    session: Any = FakeSession(rest, headers={'user-agent': 'DiscordBot (https://example.com, 1)'})
    await discord.Webhook.partial(1, 'hook', session=session).send('x')
    assert rest.requests[-1].headers['User-Agent'] == 'DiscordBot (https://example.com, 1)'


def test_sync_user_agent():
    pytest.importorskip('requests')
    rest = Rest(agent='strict')
    rest.webhook()
    with FakeSyncSession(rest) as session:
        discord.SyncWebhook.partial(1, 'hook', session=session).send('x')


def test_sync_keeps_the_user_agent_of_its_session():
    pytest.importorskip('requests')
    rest = Rest()
    rest.webhook()
    with FakeSyncSession(rest, headers={'user-agent': 'DiscordBot (https://example.com, 1)'}) as session:
        discord.SyncWebhook.partial(1, 'hook', session=session).send('x')
    assert rest.requests[-1].headers['User-Agent'] == 'DiscordBot (https://example.com, 1)'


def test_sync_exhausted():
    pytest.importorskip('requests')
    rest = Rest()
    rest.plans.extend(Fault(503) for _ in range(5))
    with FakeSyncSession(rest) as session, patch('discord.webhook.sync.time.sleep'):
        try:
            with pytest.raises(discord.DiscordServerError):
                discord.SyncWebhook.partial(1, 'hook', session=session).send('x')
        except RuntimeError as exc:
            assert str(exc) == 'Unreachable code in HTTP handling.'
            raise
        finally:
            assert [req.status for req in rest.requests] == [503] * 5


@pytest.mark.asyncio
async def test_form_fields():
    rest = Rest(limits=Limits())
    rest.webhook()
    async with FakeSession(rest, headers=UA) as session:
        async with session.request('POST', HOOK + '?wait=True', data={'content': 'hey', 'tts': 'true'}) as response:
            body = await response.json()
            assert body['tts'] and body['content'] == 'hey'
        meta = {'Content-Type': 'multipart/form-data; boundary=x'}
        field = b'--x\r\nContent-Disposition: form-data; name="files[0]"; filename="f"\r\n\r\na\r\n'
        for part in (field + field, field.replace(b'; filename="f"', b''), field.replace(b'files[0]', b'files[z]')):
            rest.expect(400)
            async with session.request('POST', HOOK, headers=meta, data=part + b'--x--\r\n') as response:
                assert response.status == 400 and (await response.json())['code'] == 50035
        encoded = b'--x\r\nContent-Disposition: form-data; name="payload_json"\r\n\r\n{"content":"wire"}\r\n'
        async with session.request('POST', HOOK + '?wait=1', headers=meta, data=encoded + b'--x--\r\n') as response:
            assert response.status == 200 and (await response.json())['content'] == 'wire'
        field = b'--x\r\nContent-Disposition: form-data; name="content"\r\n\r\nsample\r\n'
        async with session.request('POST', HOOK + '?wait=1', headers=meta, data=field + b'--x--\r\n') as response:
            assert (await response.json())['content'] == 'sample'


@pytest.mark.asyncio
async def test_socket_no_body_and_hang():
    rest = Rest()
    rest.webhook()
    async with server(rest) as base, aiohttp.ClientSession(headers=UA) as session:
        async with session.post(base + HOOK, json={'content': 'quiet'}) as response:
            assert response.status == 204 and not await response.read()
        rest.plans.append(Fault('hang', after=True))

        async def send():
            async with session.post(base + HOOK, json={'content': 'sent'}) as response:
                await response.read()

        task = asyncio.create_task(send())
        await clock.until(lambda: len(rest.messages) == 2 or task.done())
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


def test_sync_faults():
    pytest.importorskip('requests')
    rest = Rest()
    rest.webhook()
    rest.plans.extend([Fault('drop'), Fault('reset', after=True), Fault('hang'), Fault(body_delay=2)])
    import requests
    from urllib3.exceptions import ProtocolError

    delays = []
    with FakeSyncSession(rest, headers=UA, sleep=delays.append) as session:
        for count in (0, 1):
            with pytest.raises(requests.ConnectionError):
                session.post('https://example.invalid' + HOOK, json={'content': 'x'})
            assert len(rest.messages) == count
        with pytest.raises(requests.Timeout):
            session.get('https://example.invalid' + HOOK, timeout=0)
        assert session.get('https://example.invalid' + HOOK).json()['id'] == '1'
        assert delays == [2]
        rest.plans.append(Fault('reset', errno=104))
        with pytest.raises(requests.ConnectionError) as reset:
            session.get('https://example.invalid' + HOOK)
        assert isinstance(reset.value.args[0], ProtocolError) and reset.value.args[0].args[1].errno == 104
        rest.plans.append(Fault('cut'))
        with pytest.raises(requests.exceptions.ChunkedEncodingError):
            session.get('https://example.invalid' + HOOK)


@pytest.mark.parametrize('number, repeated', [(54, True), (10054, True), (104, False)])
def test_reset_number(number, repeated):
    """The library repeats a POST after the numbers of macOS and Windows, but not after that of Linux."""

    async def scenario():
        rest = Rest()
        rest.plans.append(Fault('reset', errno=number))
        async with FakeSession(rest) as session:
            post = client(session).request(Route('POST', CHANNEL), json={'content': 'x'})
            if repeated:
                await post
            else:
                with pytest.raises(ConnectionResetError):
                    await post
        return len(rest.requests)

    assert clock.run(scenario()) == 1 + repeated


def test_html_from_a_proxy():
    rest = Rest(limits=Limits(invalid_limit=1))
    rest.expect(401)
    rest.plans.append(Fault('html'))
    status, headers, _ = call(rest)
    assert (status, headers['Via'], headers['Content-Type']) == (429, '1.1 google', 'text/html')
    assert call(rest, '/users/@me', headers=UA)[0] == 401
    status, headers, _ = call(rest)
    assert status == 429 and 'Via' not in headers
    rest.limits = Limits(via=None)
    rest.plans.append(Fault('html'))
    assert 'Via' not in call(rest)[1]


def test_named_choices():
    with Rest(limits=Limits(headers=False, charge_shared=False), bad_token_status=403) as rest:
        rest.webhook()
        rest.limits.bind(Bucket('h', 1, 2, (1, 30)), ('GET', HOOK))
        assert 'X-RateLimit-Bucket' not in call(rest)[1]
        for _ in range(2):
            assert call(rest, at=NOW + 3)[1]['X-RateLimit-Scope'] == 'shared'
        rest.expect(403)
        assert call(rest, '/webhooks/1/no')[0] == 403


def test_message_boundaries():
    with Rest() as rest:
        rest.webhook()
        rest.expect(400, 400)
        assert call(rest, method='POST', body={'content': 'x', 'thread_name': 'name'})[2]['code'] == 220003
        assert call(rest, method='POST', body={'content': 'x'}, query={'thread_id': str(2**64)})[0] == 400
        assert call(rest, method='POST', body={'content': 'x'}, query={'wait': 'False'})[0] == 204
        result = call(rest, method='POST', body={'content': 'y', 'username': 'override'}, query={'wait': 'True'})[2]
        assert result['author']['username'] == 'override' and result['author']['id'] == '1'
        rest.expect(400)
        assert call(rest, CHANNEL, 'POST', {'attachments': [{'id': i} for i in range(11)]})[2]['code'] == 30015
        before = call(rest, CHANNEL, 'POST', {'content': 'x', 'nonce': 't'})[2]
        retry = {'content': 'y', 'nonce': 't', 'enforce_nonce': True}
        assert call(rest, CHANNEL, 'POST', retry, at=NOW + 300)[2] == before
        after = call(rest, CHANNEL, 'POST', retry, at=NOW + 420)[2]
        assert after['id'] != before['id'] and after['content'] == 'y'


def test_policies():
    with Rest(limits=Limits(aligned=True, code=40062), save_quiet=False, require_thread=False) as rest:
        rest.webhook()
        rest.limits.bind(Bucket('a', 1, 1, fixed=True), ('GET', '/gateway'))
        assert call(rest, '/gateway', at=NOW + 0.25)[1]['X-RateLimit-Reset-After'] == '0.750'
        assert call(rest, '/gateway', at=NOW + 0.75)[2]['code'] == 40062
        assert call(rest, method='POST', body={'content': 'lost'})[0] == 204
        assert not rest.messages
        rest.threads['7'] = dict(parent_id='2', archived=True)
        msg = call(rest, HOOK, 'POST', {'content': 'sent'}, query={'wait': 'true', 'thread_id': '7'})[2]
        path = HOOK + '/messages/' + msg['id']
        assert call(rest, path)[2]['channel_id'] == '7'
        assert call(rest, path, 'PATCH', {'embeds': [{'title': 'text'}], 'flags': 4})[2]['embeds'] == []
        assert call(rest, path, 'PATCH', {'flags': 0})[2]['embeds'][0]['title'] == 'text'
        rest.expect(400)
        assert call(rest, path, 'PATCH', {'poll': {}})[2]['code'] == 520003


def test_interaction_entrypoint():
    class Handler:
        request = Echo.handle

    with Rest() as rest:
        with pytest.raises(AttributeError):
            rest.mount(Handler(), ('PUT', '/applications/1/commands'))
        rest.mount(Echo(), ('PUT', '/applications/1/commands'), auth=True)
        assert call(rest, '/applications/1/commands', 'PUT', [])[2] == ['PUT', '/applications/1/commands', {}, [], NOW]


@pytest.mark.asyncio
async def test_sync_loopback():
    requests = pytest.importorskip('requests')
    rest = Rest()
    rest.webhook()

    def send():
        with requests.Session() as session:
            session.trust_env = False
            session.headers.update(UA)
            hook = discord.SyncWebhook.partial(1, 'hook', session=session)
            assert hook.send('via socket', wait=True).content == 'via socket'

    async with server(rest):
        await asyncio.get_running_loop().run_in_executor(None, send)
    assert [r.status for r in rest.requests] == [200]


def test_mutable_inputs():
    with Rest() as rest:
        data = {'content': 'x', 'embeds': [{'title': 'title'}], 'attachments': [{'id': 0}]}
        files = {'0': ('x', b'abc')}
        query = {'key': ['one']}
        result = call(rest, CHANNEL, 'POST', data, query=query, files=files)[2]
        data['embeds'].clear()
        files.clear()
        query['key'].clear()
        request = rest.requests[0]
        assert request.body['embeds'] == [{'title': 'title'}] and request.query['key'] == ['one']
        assert request.files == {'0': ('x', b'abc')}
        result['embeds'].clear()
        assert rest.messages[result['id']]['embeds'] == [{'type': 'rich', 'title': 'title'}]


def test_rebind():
    for fixed in (False, True):
        check_rebind(fixed)


def check_rebind(fixed):
    limits = Limits(code=0)
    route = ('GET', '/gateway')
    with Rest(limits=limits) as rest:
        limits.bind(Bucket('old', 3, 1, fixed=fixed), route)
        for _ in range(2):
            assert call(rest, '/gateway')[0] == 200
        limits.bind(Bucket('old', 1, 1, fixed=fixed), route)
        status, h, body = call(rest, '/gateway')
        assert (status, h['X-RateLimit-Remaining'], body['code']) == (429, '0', 0)
        limits.bind(Bucket('new', 1, 1, identity='old', fixed=fixed), route)
        status, h, _ = call(rest, '/gateway')
        assert (status, h['X-RateLimit-Bucket']) == (429, 'new')
        limits.bind(Bucket('new', 1, 1, identity='independent', fixed=fixed), route)
        assert call(rest, '/gateway')[0] == 200
        limits.bind(Bucket('collision', 1, 1), ('*', '/webhooks/.*'), ('*', '/channels/.*'))
        rest.mount(Echo(), ('*', '/webhooks/.*'), ('*', '/channels/.*'))
        assert call(rest, '/webhooks/channels/1')[0] == 200
        assert call(rest, '/channels/1')[0] == 200


def test_boundaries():
    for grace, expected in [(0, 429), (0.001, 200)]:
        for fixed in (True, False):
            with Rest(limits=Limits(grace=grace)) as rest:
                rest.limits.bind(Bucket('h', 1, 5, fixed=fixed), ('GET', '/gateway'))
                assert call(rest, '/gateway')[0] == 200
                status, h, _ = call(rest, '/gateway', at=Decimal(NOW) + Decimal('4.999'))
                assert status == expected
                if fixed and grace:
                    assert h['X-RateLimit-Reset-After'] == '5.000'
        with Rest(limits=Limits(grace=grace), clock_epoch=0) as rest:
            rest.limits.global_until = 5
            assert call(rest, '/gateway', at=4.998)[0] == 429
            assert call(rest, '/gateway', at=4.999)[0] == expected
            assert call(rest, '/gateway', at=5)[0] == 200
    with Rest(limits=Limits(rounding=ROUND_FLOOR)) as rest:
        rest.limits.bind(Bucket('h', 1, 0.0004), ('GET', '/gateway'))
        assert call(rest, '/gateway')[1]['X-RateLimit-Reset-After'] == '0.001'
        assert call(rest, '/gateway')[2]['retry_after'] == 0.3
    with Rest() as rest:
        for agent in ('DiscordBot (https://example.invalid 1.0)', 'python-requests/2'):
            assert call(rest, '/users/@me', headers={**AUTH, 'User-Agent': agent})[0] == 200


def test_webhook_constraints():
    with Rest(limits=Limits()) as rest:
        rest.webhook()
        rest.threads['9'] = dict(parent_id='42', archived=True)
        rest.threads['8'] = dict(parent_id='2', archived=True)
        for ident in ('9', '7'):
            rest.expect(400)
            assert call(rest, HOOK, 'POST', {'content': 'x'}, query={'thread_id': ident})[0] == 400
        assert rest.threads['9'] == dict(parent_id='42', archived=True)
        rest.expect(400)
        assert call(rest, '/webhooks/1', 'PATCH', {'channel_id': 'wrong'})[2]['code'] == 50035
        assert call(rest, '/webhooks/1', 'PATCH', {'channel_id': 3})[2]['channel_id'] == '3'
        assert call(rest, '/webhooks/1', 'PATCH', {'channel_id': 2})[2]['channel_id'] == '2'
        rest.expect(400)
        status, _, error = call(rest, HOOK, 'POST', {}, query={'thread_id': '8'})
        assert rest.threads['8']['archived'] and status == 400 and error['code'] == 50006
        rest.save_quiet = False
        for body in ({'content': 'x' * 2001}, {'content': 'x', 'flags': 32768}):
            rest.expect(400)
            assert call(rest, HOOK, 'POST', body, query={'wait': '0'})[2]['code'] == 50035
        assert call(rest, HOOK, 'POST', {'content': 'x'}, query={'thread_id': '8'})[0] == 204
        assert not rest.messages and not rest.store.events and rest.threads['8']['archived']
        query = {'with_components': '1', 'wait': '1'}
        button = {'type': 2, 'style': 1, 'label': 'go', 'custom_id': 'x'}
        controls = {'components': [{'type': 1, 'components': [button]}]}
        rest.expect(400)
        assert call(rest, HOOK, 'POST', controls, query=query)[2]['code'] == 50035
        rest.webhook(2, application_id='1')
        assert call(rest, '/webhooks/2/hook', 'POST', controls, query={'wait': '1'})[0] == 200
        sent = call(rest, HOOK, 'POST', {'content': 'x', 'embeds': [{'title': 'x'}]}, files={'0': ('a', b'abc')})[2]
        path = HOOK + '/messages/' + sent['id']
        v2 = {
            'flags': 32768,
            'content': None,
            'embeds': None,
            'components': [{'type': 13, 'file': {'url': 'attachment://a'}}],
        }
        for field in ('content', 'embeds'):
            rest.expect(400)
            partial = {k: v for k, v in v2.items() if k != field}
            assert call(rest, path, 'PATCH', partial, query=query)[2]['code'] == 50035
            assert call(rest, path)[2] == sent
        changed = call(rest, path, 'PATCH', v2, query=query)[2]
        assert changed['flags'] == 32768 and not any(changed[k] for k in ('content', 'embeds', 'attachments'))
        assert changed['components'][0]['size'] == 3
        assert call(rest, path, 'PATCH', {'flags': 0})[2]['flags'] == 32768
        # Discord accepts files in V2 messages of webhooks
        file = {'type': 13, 'file': {'url': 'attachment://a'}}
        body = {'flags': 32768, 'components': [file]}
        sent = call(rest, HOOK, 'POST', body, query=query, files={'0': ('a', b'abc')})[2]
        assert sent['components'][0]['size'] == 3 and sent['attachments'] == []
        body = {'components': [file, {'type': 10, 'content': 'abc'}]}
        edited = call(rest, HOOK + '/messages/' + sent['id'], 'PATCH', body, query=query)[2]
        assert edited['components'][0] == sent['components'][0]


def test_v2_uploads_replace_files():
    """In a channel, an edit with an upload doesn't find the old files, even if it lists them."""
    with Rest(limits=Limits()) as rest:
        a, b = ({'type': 13, 'file': {'url': 'attachment://' + name}} for name in 'ab')
        sent = call(rest, CHANNEL, 'POST', {'flags': 32768, 'components': [a]}, files={'0': ('a', b'abc')})[2]
        path = CHANNEL + '/' + sent['id']
        old = {'id': sent['components'][0]['file']['attachment_id']}
        for body in ({'components': [a, b], 'attachments': [old, {'id': 0}]}, {'components': [a, b]}):
            rest.expect(400)
            assert call(rest, path, 'PATCH', body, files={'0': ('b', b'12')})[2]['code'] == 50035
        assert call(rest, path)[2] == sent
        assert call(rest, path, 'PATCH', {'components': [b]}, files={'0': ('b', b'12')})[2]['components'][0]['size'] == 2


def test_field_limits():
    with Rest(limits=Limits()) as rest:
        rest.webhook()
        for embed in (
            {'footer': {'text': 'x' * 2049}},
            {'author': {'name': 'x' * 257}},
            {'fields': [{'value': 'x' * 1025, 'name': 'y'}]},
        ):
            rest.expect(400)
            assert call(rest, CHANNEL, 'POST', {'embeds': [embed]})[2]['code'] == 50035
        assert call(rest, CHANNEL, 'POST', {'embeds': [{'video': {}, 'title': 'x'}]})[2]['embeds'] == [
            {'type': 'rich', 'title': 'x'}
        ]
        for path in (HOOK, CHANNEL):
            rest.expect(400)
            assert (
                call(rest, path, 'POST', {'content': 'x', 'allowed_mentions': {'replied_user': 'bad'}})[2]['code'] == 50035
            )
            for meta in (
                {'filename': 7},
                {'title': False},
                {'description': 'a' * 1025},
                {'waveform': 7},
                {'duration_secs': False},
            ):
                rest.expect(400)
                assert (
                    call(rest, path, 'POST', {'attachments': [{'id': 0, **meta}]}, files={'0': ('x', b'x')})[2]['code']
                    == 50035
                )
            assert (
                call(rest, path, 'POST', {'attachments': [{'id': 0, 'description': 'a' * 1024}]}, files={'0': ('x', b'x')})[
                    0
                ]
                == 200
            )
            poll = {'question': {'text': 'Choice?'}, 'answers': [{'poll_media': {'text': c}} for c in 'ab'], 'duration': 1}
            result = call(rest, path, 'POST', {'poll': poll}, query={'wait': '1'})[2]['poll']
            assert result == dict(
                question=poll['question'],
                answers=[dict(answer_id=i, **a) for i, a in enumerate(poll['answers'], 1)],
                expiry='2023-11-14T23:13:20+00:00',
                allow_multiselect=False,
                layout_type=1,
                results=dict(is_finalized=False, answer_counts=[]),
            )
            body = {'content': '<@1> <@&2> @everyone'}
            msg = call(rest, path, 'POST', body, query={'wait': '1'})[2]
            assert (
                msg['mentions'] == [payloads.rest_user(payloads.user('1'))]
                and msg['mention_roles'] == ['2']
                and msg['mention_everyone']
            )
        for nonce in (0, ''):
            body = {'content': 'x', 'nonce': nonce, 'enforce_nonce': True}
            assert call(rest, CHANNEL, 'POST', body)[2] == call(rest, CHANNEL, 'POST', body)[2]


def form(raw, text, index):
    result = aiohttp.FormData(quote_fields=False)
    result.add_field('payload_json', json.dumps({'content': text, 'attachments': [{'id': index}]}))
    result.add_field(f'files[{index}]', raw, filename='x.dat', content_type='application/octet-stream')
    return result


@pytest.mark.asyncio
async def test_mount_files():
    rest = Rest(file_size=2)
    api = Interactions()
    rest.mount(api, ('*', '/interactions/.*'), ('*', '/webhooks/.*'), interaction=True)
    event = api.deliver(lambda: NOW, attachment_size_limit=3)
    callback = f'/interactions/{event["id"]}/{event["token"]}/callback'
    hook = f'/webhooks/{event["application_id"]}/{event["token"]}'
    assert call(rest, callback, 'POST', {'type': 4, 'data': {'content': 'start'}})[0] == 204
    local = FakeSession(rest, now=lambda: NOW)
    async with server(rest, now=lambda: NOW) as base, local as memory, aiohttp.ClientSession() as network:
        for session in (memory, network):
            async with session.request('POST', base + hook, data=form(b'abc', 'follow', 0)) as response:
                item = (await response.json())['attachments'][0]
                assert (item['filename'], item['size']) == ('x.dat', 3)
        try:
            import requests
        except ImportError:
            pass
        else:
            with FakeSyncSession(rest, now=lambda: NOW) as sync:
                result = sync.post(
                    base + hook,
                    data={'payload_json': json.dumps({'attachments': [{'id': 0}]})},
                    files={'files[0]': ('x.dat', b'abc')},
                )
                assert isinstance(result, requests.Response)
                assert result.json()['attachments'][0]['size'] == 3
        rest.expect(400)
        assert call(rest, hook, 'POST', {'attachments': [{'id': 1}]}, files={'0': ('x', b'abc')})[2]['code'] == 50035
        rest.expect(400)
        assert call(rest, hook, 'POST', {'attachments': [{'id': 0}]}, files={'0': ('x', b'abcd')})[2]['code'] == 50045
        api.assert_clean(50035, 50045)
        rest.expect(400)
        assert call(rest, CHANNEL, 'POST', {}, files={'0': ('x', b'abc')})[2]['code'] == 50045


@pytest.mark.asyncio
async def test_session_contract():
    class Handler:
        def handle(self, method, path, query, body, now, files=None):
            return 200, {}, dict(flags=4, embeds=[{}], keys=query.getall('k'))

    with pytest.raises(AssertionError, match='Unused plans'):
        with Rest() as rest:
            rest.plans.append(Fault())
    rest = Rest()
    rest.mount(Handler(), ('GET', '/gateway'))
    async with FakeSession(rest) as session:
        async with session.request('GET', '/gateway?k=a&k=b', params=[('k', 'c'), ('k', 'd')]) as response:
            assert await response.json() == dict(flags=4, embeds=[{}], keys=['a', 'b', 'c', 'd'])
    with pytest.raises(RuntimeError, match='Session is closed'):
        async with session.request('GET', '/gateway'):
            pytest.fail('closed request ran')


@clock.fake_clock
async def test_async_timeouts():
    rest = Rest()
    async with FakeSession(rest) as session:
        for plan, timeout in [
            (Fault('hang'), 0.02),
            (Fault(body_delay=0.03), aiohttp.ClientTimeout(sock_read=0.02)),
            (Fault(gate=asyncio.Event()), aiohttp.ClientTimeout(sock_read=0.02)),
            (Fault(delay=0.01, body_delay=0.02), aiohttp.ClientTimeout(total=0.02)),
        ]:
            rest.plans.append(plan)
            before = time.monotonic()
            with pytest.raises(asyncio.TimeoutError):
                async with session.request('GET', '/gateway', timeout=timeout) as response:
                    await response.read()
            assert time.monotonic() - before == pytest.approx(0.02)
        rest.plans.append(Fault(ValueError('timed'), delay=1))
        before = time.monotonic()
        with pytest.raises(ValueError, match='timed'):
            async with session.request('GET', '/gateway'):
                pytest.fail()
        assert time.monotonic() - before == pytest.approx(1)
        gate = threading.Event()
        gate.set()
        rest.plans.append(Fault(gate=gate))
        with pytest.raises(TypeError, match='asyncio.Event'):
            async with session.request('GET', '/gateway'):
                pytest.fail()


@pytest.mark.asyncio
async def test_sync_waits():
    requests = pytest.importorskip('requests')
    rest = Rest()
    url = 'https://example.invalid/gateway'
    delays = []
    with FakeSyncSession(rest, sleep=delays.append) as session:
        rest.plans.append(Fault(ValueError('timed'), delay=1))
        with pytest.raises(ValueError, match='timed'):
            session.get(url)
        assert delays == [1]
        gate = threading.Event()
        gate.set()
        rest.plans.append(Fault(gate=gate, delay=0.75))
        with patch('fakes.http.time.monotonic', side_effect=[0.0, 0.5]):
            with pytest.raises(requests.ReadTimeout):
                session.get(url, timeout=(None, 1))
        assert delays[-1] == 0.5
        for plan in (Fault('hang'), Fault(gate=threading.Event()), Fault(delay=1), Fault(body_delay=1)):
            rest.plans.append(plan)
            with pytest.raises(requests.ReadTimeout):
                session.get(url, timeout=(None, 0.01))
        rest.plans.append(Fault(gate=asyncio.Event()))
        with pytest.raises(TypeError, match='threading.Event'):
            session.get(url)
    for kind in ('hang', None):
        entered = threading.Event()

        class Gate(threading.Event):
            def wait(self, timeout=None):
                entered.set()
                return super().wait(timeout)

        session = FakeSyncSession(rest)
        gate = Gate()
        if kind:
            session.closed = gate
        rest.plans.append(Fault(kind, gate=None if kind else gate))
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(session.get, url)
            try:
                assert entered.wait(5)
                session.close()
                assert session.closed.is_set()
                with pytest.raises(requests.ConnectionError, match='closed'):
                    future.result(timeout=5)
            finally:
                gate.set()


def test_bot_identity():
    with Rest(bots={'bot': '1', 'alias': '1', 'other': '2'}, limits=Limits(global_limit=2)) as rest:
        rest.limits.bind(Bucket('user', 1, 1), ('GET', '/users/@me'))
        alias = {'Authorization': 'Bot alias'}
        assert call(rest, '/users/@me')[2]['id'] == '1'
        assert call(rest, '/users/@me', headers=alias)[1]['X-RateLimit-Scope'] == 'user'
        assert call(rest, '/gateway', headers=alias)[1]['X-RateLimit-Scope'] == 'global'
        assert call(rest, '/users/@me', headers={'Authorization': 'Bot other'})[2]['id'] == '2'

    with Rest(bots={'bot': '1', 'other': '2'}) as rest:
        body = {'content': 'first', 'nonce': 'same', 'enforce_nonce': True}
        msg = call(rest, CHANNEL, 'POST', body)[2]
        other = call(rest, CHANNEL, 'POST', body, headers={'Authorization': 'Bot other'})[2]
        assert other['id'] != msg['id'] and other['author']['id'] == '2'
        assert call(rest, CHANNEL, 'POST', body, at=NOW + 300)[2] == msg
        assert call(rest, CHANNEL, 'POST', body, at=NOW + 301)[2]['id'] != msg['id']


def test_ownership():
    with Rest() as rest:
        rest.webhook(application_id='7')
        rest.webhook(2, 'two')
        update = dict(name='renamed', avatar='face', channel_id='2')
        edited = call(rest, '/webhooks/1', 'PATCH', update)[2]
        assert {key: edited[key] for key in update} == update
        rest.expect(400)
        status, _, error = call(rest, HOOK, 'POST', {'content': 'x'}, query={'with_components': 'TRUE'})
        assert status == 400 and error['code'] == 50035
        fields = dict(
            content='hello',
            tts=True,
            flags=4096,
            components=[
                {'type': 1, 'id': 7, 'components': [{'type': 2, 'id': 8, 'style': 1, 'label': 'ok', 'custom_id': 'one'}]}
            ],
        )
        msg = call(rest, HOOK, 'POST', fields, query={'wait': '1'})[2]
        assert {key: msg[key] for key in fields} == fields
        assert msg['author'] == payloads.rest_user(payloads.user('1', username='renamed', avatar='face', bot=True))
        assert (msg['webhook_id'], msg['application_id'], msg['channel_id']) == ('1', '7', '2')
        target = '/messages/' + msg['id']
        for method in ('GET', 'PATCH', 'DELETE'):
            rest.expect(404)
            assert call(rest, '/webhooks/2/two' + target, method, {'content': 'other'})[2]['code'] == 10008
        # A bot and a webhook can have the same fixture ID.
        for method, code in [('PATCH', 50005), ('DELETE', 50013)]:
            rest.expect(403)
            assert call(rest, CHANNEL + '/' + msg['id'], method, {'content': 'bot'})[2]['code'] == code
        assert call(rest, HOOK + target)[2] == msg


def test_mount_snapshot():
    class Mutating:
        def handle(self, method, path, query, body, now, files=None):
            query['key'].clear()
            body['nested'].clear()
            assert files is not None
            files.clear()
            return 204, {}, None

    with Rest(file_size=2) as rest:
        rest.mount(Mutating(), ('POST', CHANNEL), auth=True)
        rest.mount(Echo(), ('*', '/channels/.*'))
        rest.expect(401)
        assert call(rest, CHANNEL, 'POST', {}, headers=UA)[0] == 401
        body, query, files = {'nested': [1]}, {'key': ['v']}, {'0': ('name', b'abc')}
        assert call(rest, CHANNEL, 'POST', body, query=query, files=files, size=25 * MIB + 1)[0] == 204
        req = rest.requests[-1]
        assert req.query == {'key': ['v']} and req.body == {'nested': [1]} and req.files == {'0': ('name', b'abc')}
        assert (query, body, files) == (req.query, req.body, req.files)


def test_limit_pairs():
    # Each row supplies a valid request at the limit and the same request one unit beyond it.
    for maximum, make, code in (
        (20 * MIB, lambda n: dict(files={'0': ('x', bytes(n))}), 50045),
        (25 * MIB, lambda n: dict(size=n), 40005),
        (10, lambda n: dict(files={str(i): (str(i), b'x') for i in range(n)}), 30015),
        (2000, lambda n: dict(body={'content': 'x' * n}), 50035),
        (25, lambda n: dict(body={'nonce': 'x' * n}), 50035),
        (100, lambda n: dict(body={'allowed_mentions': {'users': [str(i + 1) for i in range(n)]}}), 50035),
        (100, lambda n: dict(body={'allowed_mentions': {'roles': [str(i + 1) for i in range(n)]}}), 50035),
        (10, lambda n: dict(body={'embeds': [{'title': 't'}] * n}), 50035),
        (25, lambda n: dict(body={'embeds': [{'fields': [{'name': 'n', 'value': 'v'}] * n}]}), 50035),
        (256, lambda n: dict(body={'embeds': [{'title': 'x' * n}]}), 50035),
        (4096, lambda n: dict(body={'embeds': [{'description': 'x' * n}]}), 50035),
        (256, lambda n: dict(body={'embeds': [{'fields': [{'name': 'x' * n, 'value': 'v'}]}]}), 50035),
        (1024, lambda n: dict(body={'embeds': [{'fields': [{'name': 'n', 'value': 'x' * n}]}]}), 50035),
        (256, lambda n: dict(body={'embeds': [{'author': {'name': 'x' * n}}]}), 50035),
        (2048, lambda n: dict(body={'embeds': [{'footer': {'text': 'x' * n}}]}), 50035),
        (6000, lambda n: dict(body={'embeds': [{'description': 'a' * 3000}, {'description': 'b' * (n - 3000)}]}), 50035),
        (1024, lambda n: dict(body={'attachments': [{'id': 0, 'description': 'x' * n}]}, files={'0': ('x', b'x')}), 50035),
    ):
        with Rest() as rest:
            for n in (maximum, maximum + 1):
                kwargs = make(n)
                body = {'content': 'x', **kwargs.pop('body', {})}
                if n > maximum:
                    rest.expect(400)
                status, _, data = call(rest, CHANNEL, 'POST', body, **kwargs)
                if n > maximum:
                    assert (status, data.get('code')) == (400, code), (maximum, data)
                else:
                    assert status == 200, (maximum, data)
                    for key in ('content', 'nonce'):
                        if key in body:
                            assert data[key] == body[key]
                    if 'embeds' in body:
                        expected = [dict(item, type='rich') for item in body['embeds']]
                        for item in expected:
                            if 'fields' in item:
                                item['fields'] = [{'inline': False, **field} for field in item['fields']]
                        assert data['embeds'] == expected
                    if 'files' in kwargs:
                        assert [(a['filename'], a['size']) for a in data['attachments']] == [
                            (name, len(raw)) for name, raw in kwargs['files'].values()
                        ]
                    if 'attachments' in body:
                        assert data['attachments'][0]['description'] == body['attachments'][0]['description']
    with Rest() as rest:
        maximum_id = str(2**64 - 1)
        assert call(rest, f'/channels/{maximum_id}/messages', 'POST', {'content': 'x'})[2]['channel_id'] == maximum_id
        rest.expect(400)
        assert call(rest, f'/channels/{2**64}/messages', 'POST', {'content': 'x'})[2]['code'] == 50035


@clock.fake_clock
async def test_close_pending():
    rest = Rest()
    gate = asyncio.Event()
    rest.plans.extend([Fault('hang'), Fault(gate=gate), Fault(delay=10), Fault(body_delay=10), Fault(gate=gate)])
    async with FakeSession(rest) as session:

        async def fetch():
            async with session.request('GET', '/gateway') as response:
                await response.read()

        tasks = [asyncio.create_task(fetch()) for _ in rest.plans]
        await clock.settle()
        assert all(not t.done() for t in tasks)
        cancelled = tasks.pop()
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        await session.close()
        await clock.settle()
        assert not gate.is_set()
        assert all(t.done() for t in tasks)
        for task in tasks:
            with pytest.raises(aiohttp.ServerDisconnectedError):
                await task


@asynccontextmanager
async def webhook_client(rest, network):
    rest.webhook()
    session: Any = aiohttp.ClientSession() if network else FakeSession(rest)
    async with session:
        yield discord.Webhook.partial(1, 'hook', session=session)


@pytest.mark.asyncio
async def test_empty_webhook_responses():
    for network in (True, False):
        rest = Rest()
        rest.plans.extend([Fault(body_delay=10), Fault(body_delay=10)])
        async with server(rest), webhook_client(rest, network) as hook:
            await asyncio.wait_for(hook.send('quiet'), timeout=2)
            await asyncio.wait_for(hook.delete(), timeout=2)
        assert [r.status for r in rest.requests] == [204, 204]


def test_sync_empty_webhook_responses():
    pytest.importorskip('requests')
    rest = Rest()
    rest.webhook()
    rest.plans.extend([Fault(body_delay=10), Fault(body_delay=10), Fault(body_delay=10)])
    delays = []
    with FakeSyncSession(rest, sleep=delays.append) as session:
        hook = discord.SyncWebhook.partial(1, 'hook', session=session)
        hook.send('quiet')
        assert not delays
        assert hook.send('visible', wait=True).content == 'visible'
        hook.delete()
    assert [r.status for r in rest.requests] == [204, 200, 204]
    assert delays == [10]


@pytest.mark.asyncio
async def test_cancel_webhook_batch():
    for network in (True, False):
        rest = Rest()
        async with server(rest), webhook_client(rest, network) as hook:

            async def batch():
                for i in range(5):
                    await hook.send(str(i))
                    if i == 0:
                        asyncio.get_running_loop().call_soon(task.cancel)

            task = asyncio.create_task(batch())
            with pytest.raises(asyncio.CancelledError):
                await task
        # Cancellation can race the second write, before its acknowledgement.
        assert 1 <= len(rest.requests) <= 2


@pytest.mark.asyncio
async def test_peer_timeout():
    rest = Rest()
    rest.plans.append(Fault(body_delay=0.15))
    async with server(rest) as base, aiohttp.ClientSession() as session:
        async with session.get(base + '/gateway', timeout=aiohttp.ClientTimeout(sock_read=0.04)) as response:
            with pytest.raises(asyncio.TimeoutError):
                await response.read()
        # Let the server finish writing before teardown can cancel it.
        await asyncio.sleep(0.2)
        async with session.get(base + '/gateway') as response:
            assert response.status == 200

    class Broken:
        def handle(self, *args, **kwargs):
            raise ConnectionResetError('handler failure')

    rest.mount(Broken(), ('GET', '/gateway'))
    with pytest.raises(AssertionError, match='handler failure'):
        async with server(rest) as base, aiohttp.ClientSession() as session:
            async with session.get(base + '/gateway') as response:
                assert response.status == 500


def test_mount_caller():
    class Caller:
        def handle(self, method, path, query, body, now, files=None, bot='untold'):
            return 200, {}, bot

    with Rest(bots={'one': '1', 'two': '2'}) as rest:
        rest.mount(Caller(), ('*', '/told'), caller=True)
        rest.mount(Caller(), ('*', '/untold'))
        for token, bot in (('one', '1'), ('two', '2'), ('three', None)):
            assert call(rest, '/told', headers={'Authorization': 'Bot ' + token})[2] == bot
        assert call(rest, '/untold', headers={'Authorization': 'Bot one'})[2] == 'untold'


def test_shared_ids():
    """Applications with a store of their own next to the one of Rest."""
    ids = Ids()
    api = Interactions(ids=ids)
    with Rest(ids=ids) as rest:
        message = call(rest, CHANNEL, 'POST', {'content': 'x'})[2]
        assert api.deliver(lambda: NOW)['id'] != message['id']


def test_gateways():
    one, two = (Gateway(lambda: 0, token=f'token{i}', bot_id=i, max_concurrency=i) for i in (1, 2))
    two.url = 'ws://127.0.0.1:2/gw'
    with Rest(gateways=[one, two], bots={'third': '3'}) as rest:
        for gw, url in ((one, 'ws://127.0.0.1/gw'), (two, 'ws://127.0.0.1:2/gw')):
            auth = {'Authorization': 'Bot ' + gw.token}
            assert call(rest, '/users/@me', headers=auth)[2] == dict(
                gw.user, locale='en-US', mfa_enabled=False, premium_type=0, flags=0, public_flags=0, primary_guild=None
            )
            assert call(rest, '/gateway/bot', headers=auth)[2] == dict(url=url, shards=1, session_start_limit=gw.limit())
            assert call(rest, '/gateway', headers=auth)[2] == dict(url=url)
        assert call(rest, '/gateway', headers=UA)[2] == dict(url=one.url)
        # A bot without a gateway still gets the unreachable URL.
        other = call(rest, '/gateway/bot', headers={'Authorization': 'Bot third'})[2]
        assert other['url'] == 'wss://gateway.invalid/' and other['session_start_limit'] == rest.session_start


@pytest.mark.parametrize('scale', [1, 0.01])
def test_limit_scale(scale):
    async def send():
        rest = Rest(limits=Limits.measured(scale=scale))
        async with FakeSession(rest) as session:
            http = client(session)
            start = asyncio.get_running_loop().time()
            for _ in range(20):
                await http.request(Route('POST', CHANNEL), json={'content': 'x'})
            assert {request.status for request in rest.requests} == {200}
            return asyncio.get_running_loop().time() - start

    # Five messages at once, and then one per second. The library learns that from the replies. It waits 10 ms longer
    # than it has to a few times, which is as long as a whole step at the scale of 0.01.
    assert clock.run(send()) == pytest.approx(15 * scale, abs=0.07)


def test_limit_clock():
    def limited(**kwargs):
        return [call(rest, '/gateway/bot', **kwargs)[0] for _ in range(3)]

    for now in (0, NOW):
        at = now
        with Rest(limits=Limits.measured(now=lambda: at)) as rest:
            assert limited() == [200, 200, 429]
            headers = call(rest, '/gateway/bot')[1]
            assert headers['X-RateLimit-Reset'] == f'{NOW + 5}.000' and headers['X-RateLimit-Reset-After'] == '5.000'
            at += 5
            assert limited() == [200, 200, 429]  # though the transport's clock stands still
    with Rest() as rest:
        assert limited() == [200, 200, 429] and limited() == [429] * 3


def test_fault_for_one_route():
    rest = Rest(limits=Limits())
    hook = rest.webhook()
    rest.plans.extend([Fault(502, only=('POST', '/webhooks/.*')), Fault(503, only=('*', HOOK)), Fault(500)])
    assert call(rest, '/api/v10/users/@me')[0] == 500
    assert call(rest, '/users/@me')[0] == 200
    assert call(rest, '/webhooks/1', 'GET')[0] == 200
    assert call(rest)[0] == 503
    assert call(rest)[2]['id'] == hook['id']
    with pytest.raises(AssertionError, match='Unused plans'):
        rest.assert_clean()
    assert call(rest, HOOK, 'POST', {'content': 'x'})[0] == 502
    assert call(rest, HOOK, 'POST', {'content': 'x'})[0] == 204
    rest.assert_clean()
    assert not Fault(only=('GET', '/users')).fits('GET', '/users/@me')


def test_slow_server():
    async def scenario():
        rest = Rest(limits=Limits(), delay=2)
        rest.webhook()
        rest.plans.extend([Fault(), Fault(delay=1)])
        async with FakeSession(rest, headers=UA) as session:
            took = []
            for _ in range(4):
                start = time.monotonic()
                async with session.request('GET', 'https://discord.com' + HOOK):
                    took.append(time.monotonic() - start)
            assert took == [0, 1, 2, 2]
            assert [request.at - rest.requests[0].at for request in rest.requests] == [0, 0, 1, 3]

    clock.run(scenario())
