"""Regression examples, including the real clients against loopback and memory."""

import asyncio
import time
from decimal import ROUND_HALF_UP
from typing import Any
from unittest.mock import patch

import aiohttp
import discord
import pytest
from discord.http import HTTPClient, Route

from fakes import clock, payloads
from fakes.http import AGENT, JSON, MIB, Bucket, FakeSession, FakeSyncSession, Fault, Limits, Rest, server

NOW = 1700000000
HOOK = '/webhooks/1/hook'
CHANNEL = '/channels/2/messages'
UA = {'User-Agent': AGENT}
AUTH = {**UA, 'Authorization': 'Bot bot'}


def call(rest, path=HOOK, method='GET', body=None, headers=AUTH, at: Any = NOW, **kwargs):
    return rest.handle(method, path, kwargs.pop('query', {}), body, lambda: at, headers=headers, **kwargs)


def test_login():
    with Rest(bots={'bot': '42', 'alt': '77'}) as rest:
        rest.expect(401, 401, 401, 401, 403)
        for path in ('/users/@me', '/applications/@me', '/gateway/bot'):
            assert call(rest, path, headers=UA)[0] == 401
        assert call(rest, '/users/@me', headers={**UA, 'Authorization': 'bot'})[0] == 401
        assert call(rest, '/gateway', headers={})[2]['code'] == 40333
        assert call(rest, '/gateway', headers=UA)[2] == {'url': 'wss://gateway.invalid/'}
        assert call(rest, '/gateway/bot')[2] == dict(
            url=rest.gateway,
            shards=1,
            session_start_limit=dict(total=1000, remaining=1000, reset_after=86400000, max_concurrency=1),
        )
        for path, kind in (
            ('/users/@me', 'user'),
            ('/applications/@me', 'application'),
            ('/oauth2/applications/@me', 'application'),
        ):
            for prefix in ('/api', '/api/v9', '/api/v10'):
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
    def handle(self, method, path, query, body, now):
        return 200, {'X-Reply': 'yes'}, [method, path, dict(query), body, now()]


def test_global_and_mounts():
    with Rest() as rest:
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


def test_shared():
    limits = Limits(via=None)
    limits.bind(Bucket('shared', 10, 64.57, (1, 1336.57)), ('*', r'/guilds/\d+/.*'))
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
            'Retry-After': '1337',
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
    with Rest() as rest:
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
        assert edit['mentions'] == [payloads.user(3)] and edit['mention_roles'] == ['4'] and edit['mention_everyone']
        assert edit['edited_timestamp'] == '2023-11-14T22:13:35+00:00'
        assert call(rest, path, 'DELETE')[::2] == (204, None)
        assert not rest.messages
        rest.expect(404)
        assert call(rest, path)[2]['code'] == 10008


def test_validation():
    with Rest() as rest:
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
            {'allowed_mentions': {'parse': ['roles'], 'roles': ['1']}},
            {'allowed_mentions': {'users': ['1'] * 101}},
        ]
        for body in errors:
            rest.expect(400)
            status, _, data = call(rest, CHANNEL, 'POST', body)
            assert status == 400 and data['code'] == 50035 and data['message'] == 'Invalid Form Body'
            error = next(iter(data['errors'].values()))['_errors'][0]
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
        body = {'attachments': [{'id': 42, 'description': 'sample'}]}
        sent = call(rest, method='POST', body=body, files={'42': ('a.txt', b'abc')}, query={'wait': 'false'})[2]
        assert sent is not None
        attachment = sent['attachments'][0]
        assert attachment['size'] == 3 and attachment['filename'] == 'a.txt' and attachment['description'] == 'sample'
        path = HOOK + '/messages/' + sent['id']
        rest.expect(400)
        assert call(rest, path, 'PATCH', {}, files={'1': ('b.txt', b'b')})[0] == 400
        edit = {'attachments': [{'id': attachment['id'], 'description': 'updated', 'is_spoiler': True}, {'id': 1}]}
        attachments = call(rest, path, 'PATCH', edit, files={'1': ('b.txt', b'1')})[2]['attachments']
        assert attachments[0]['flags'] == 8 and attachments[0]['description'] == 'updated' and attachments[1]['size'] == 1
        assert not call(rest, path, 'PATCH', {'attachments': []})[2]['attachments']


def client(session: Any):
    http = HTTPClient(asyncio.get_running_loop())
    setattr(http, '_HTTPClient__session', session)
    http._global_over = asyncio.Event()
    http._global_over.set()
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
        assert (await get())['url'] == rest.gateway and not first.done()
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
    rest = Rest()
    rest.webhook()
    async with server(rest) as base:
        async with aiohttp.ClientSession(headers=UA) if network else FakeSession(rest, headers=UA) as session:
            for kind in ('drop', 'reset', 502, 503):
                for after in (False, True):
                    rest.plans.append(Fault(kind, after=after))
                    before = len(rest.messages)

                    async def post():
                        async with session.request('POST', base + HOOK, json={'content': 'x'}) as response:
                            return response.status

                    if isinstance(kind, int):
                        assert await post() == kind
                    else:
                        with pytest.raises((aiohttp.ClientConnectionError, ConnectionError)):
                            await post()
                    assert len(rest.messages) == before + after
            rest.plans.extend([Fault('type'), Fault('json'), Fault(body_delay=0.001)])
            async with session.request('GET', base + HOOK) as response:
                assert response.headers['Content-Type'] == 'text/plain'
            async with session.request('GET', base + HOOK) as response:
                with pytest.raises(ValueError):
                    await response.json()
            async with session.request('GET', base + HOOK) as response:
                assert (await response.json())['id'] == '1'


@pytest.mark.asyncio
@pytest.mark.xfail(strict=True, raises=discord.Forbidden, reason='HTTPClient omits the comma in DiscordBot (URL, version)')
async def test_http_user_agent():
    rest = Rest()
    rest.expect(403)
    await client(FakeSession(rest)).request(Route('GET', '/users/@me'))


@pytest.mark.asyncio
@pytest.mark.xfail(strict=True, raises=discord.Forbidden, reason='Webhook does not send a DiscordBot User-Agent')
async def test_webhook_user_agent():
    rest = Rest()
    rest.webhook()
    rest.expect(403)
    session: Any = FakeSession(rest)
    await discord.Webhook.partial(1, 'hook', session=session).send('x')


@pytest.mark.xfail(strict=True, raises=discord.Forbidden, reason='SyncWebhook does not send a DiscordBot User-Agent')
def test_sync_user_agent():
    pytest.importorskip('requests')
    rest = Rest()
    rest.webhook()
    rest.expect(403)
    with FakeSyncSession(rest) as session:
        discord.SyncWebhook.partial(1, 'hook', session=session).send('x')


@pytest.mark.xfail(strict=True, raises=RuntimeError, reason='SyncWebhook treats an exhausted error Response as absent')
def test_sync_exhausted():
    pytest.importorskip('requests')
    rest = Rest()
    rest.plans.extend(Fault(503) for _ in range(5))
    with FakeSyncSession(rest) as session, patch('discord.webhook.sync.time.sleep'):
        with pytest.raises(discord.DiscordServerError):
            discord.SyncWebhook.partial(1, 'hook', session=session).send('x')


@pytest.mark.asyncio
async def test_form_fields():
    rest = Rest()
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
        after = call(rest, CHANNEL, 'POST', {'content': 'y', 'nonce': 't', 'enforce_nonce': True}, at=NOW + 180)[2]
        assert after['id'] != before['id'] and after['content'] == 'y'


def test_policies():
    with Rest(limits=Limits(aligned=True, code=40062), save_quiet=False, require_thread=False) as rest:
        rest.webhook()
        rest.limits.bind(Bucket('a', 1, 1), ('GET', '/gateway'))
        assert call(rest, '/gateway', at=NOW + 0.25)[1]['X-RateLimit-Reset-After'] == '0.750'
        assert call(rest, '/gateway', at=NOW + 0.75)[2]['code'] == 40062
        assert call(rest, method='POST', body={'content': 'lost'})[0] == 204
        assert not rest.messages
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
        rest.mount(Handler(), ('PUT', '/applications/1/commands'), auth=True)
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
