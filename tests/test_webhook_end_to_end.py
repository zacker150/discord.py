"""Sends webhook messages with real aiohttp and requests sessions to tests/fakes on 127.0.0.1, with the real clock."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import select
import socket
import ssl
import struct
import sys
import threading
import time
from unittest import mock

import aiohttp
import pytest
import requests
import urllib3
from yarl import URL

import discord
from discord import utils
from fakes.clock import until
from fakes.http import Bucket, Fault, Limits, Rest, server

TOKEN = 'a' * 68
JSON = {'Content-Type': 'application/json'}
VIA = {**JSON, 'Via': '1.1 google'}
HTML_429 = (429, {'Content-Type': 'text/html', 'Via': '1.1 google'}, b'<html>slow down</html>')
# asyncio may fire a timer one tick of the clock early. The way to the real Discord takes longer than a tick, but here
# the request would arrive before the reset. A tick is 15.6 ms on Windows before Python 3.13, and tiny elsewhere.
LATENCY = 2.5 * time.get_clock_info('monotonic').resolution

both = pytest.mark.parametrize('kind', ['async', 'sync'])


class WebhookAPI(Rest):
    """Discord with one webhook. It accepts `limit` requests per `seconds`, and tells how many are left."""

    webhook_ids = iter(range(5000, 6000))  # The library remembers the limits of a webhook as long as the process runs

    def __init__(self, *faults, limit=1, seconds=0.5):
        super().__init__(limits=Limits(now=time.monotonic), delay=LATENCY)
        self.limits.bind(Bucket('webhook', limit, seconds, fixed=True), ('*', '/webhooks/.*'))
        self.webhook_id = next(self.webhook_ids)
        self.webhook(self.webhook_id, TOKEN)
        self.plans.extend(faults)

    @property
    def statuses(self):
        return [request.status for request in self.requests]

    @property
    def texts(self):
        return [message['content'] for message in self.messages.values()]


def running(api):
    return server(api, now=time.monotonic)


def limited(retry_after, headers={}):
    return 429, {**VIA, **headers}, json.dumps({'retry_after': retry_after, 'message': 'slow down'}).encode()


def quota(remaining, reset_after):
    return {'X-Ratelimit-Remaining': str(remaining), 'X-Ratelimit-Reset-After': str(reset_after)}


async def in_thread(func):
    """Runs a client in its own thread, since the server needs this one. Returns its result or exception."""
    loop = asyncio.get_running_loop()
    done = loop.create_future()

    def run():
        try:
            result = func()
        except Exception as exc:
            result = exc
        loop.call_soon_threadsafe(lambda: done.done() or done.set_result(result))

    threading.Thread(target=run, daemon=True).start()
    return await asyncio.wait_for(done, 30)  # A hang. The machine may be busy.


async def send(kind, api, *texts):
    """A program that sends messages one after the other. Returns None or its error."""

    async def main():
        async with aiohttp.ClientSession() as session:
            webhook = discord.Webhook.partial(api.webhook_id, TOKEN, session=session)
            for text in texts:
                await webhook.send(text)

    def sync_main():
        with requests.Session() as session:
            webhook = discord.SyncWebhook.partial(api.webhook_id, TOKEN, session=session)
            for text in texts:
                webhook.send(text)

    return await in_thread(sync_main if kind == 'sync' else lambda: asyncio.run(main()))


@both
@pytest.mark.asyncio
async def test_messages_keep_to_the_limit(kind):
    """In one program, and with a new thread and event loop for each message."""
    api = WebhookAPI(limit=2, seconds=0.3)
    async with running(api):
        assert await send(kind, api, '1', '2', '3') is None
        for text in '456':
            assert await send(kind, api, text) is None
    assert api.texts == list('123456')
    assert api.statuses == [204] * 6


@pytest.mark.asyncio
async def test_simultaneous_messages_keep_to_the_limit():
    api = WebhookAPI(limit=2, seconds=0.3)
    async with running(api), aiohttp.ClientSession() as session:
        webhook = discord.Webhook.partial(api.webhook_id, TOKEN, session=session)
        await asyncio.wait_for(asyncio.gather(*(webhook.send(text) for text in '123456')), 30)
    assert api.texts == list('123456')
    assert api.statuses == [204] * 6


@both
@pytest.mark.asyncio
async def test_send_returns_before_the_limit_resets(kind):
    api = WebhookAPI(seconds=3600)  # A send that waits for the reset is a hang
    async with running(api):
        assert await send(kind, api, 'hi') is None
    assert api.texts == ['hi']


@pytest.mark.asyncio
async def test_timeout_of_a_delivered_message():
    """The timeout is shorter than the limit. The message was delivered, so it is no error, and the next one gets its turn."""
    api = WebhookAPI(seconds=4)
    async with running(api), aiohttp.ClientSession() as session:
        webhook = discord.Webhook.partial(api.webhook_id, TOKEN, session=session)
        first = asyncio.create_task(webhook.send('1'))
        await asyncio.wait_for(until(lambda: api.messages), 30)
        second = asyncio.create_task(webhook.send('2'))
        await asyncio.wait_for(first, 3)
        await asyncio.wait_for(second, 30)
    assert api.texts == ['1', '2']
    assert api.statuses == [204, 204]


@pytest.mark.asyncio
async def test_threads_with_event_loops_share_a_webhook():
    """The second program starts while the first one waits for its reply."""
    gate = asyncio.Event()
    api = WebhookAPI(Fault(gate=gate), limit=2, seconds=0.3)
    async with running(api):
        first = asyncio.create_task(send('async', api, *'123'))
        await asyncio.wait_for(until(lambda: api.requests), 30)
        second = asyncio.create_task(send('async', api, *'123'))
        with contextlib.suppress(asyncio.TimeoutError):  # If it waits for the first one, it doesn't send
            await asyncio.wait_for(until(lambda: len(api.requests) > 1), 2)
        gate.set()
        assert await asyncio.gather(first, second) == [None, None]
    assert sorted(api.texts) == list('112233')


@pytest.mark.asyncio
async def test_log_handler_reports_its_own_limit():
    """The library warns that the webhook is limited, and a logging handler sends the warning to that webhook."""

    class Handler(logging.Handler):
        def emit(self, record):
            send_from_here(self.format(record))

    def main():
        nonlocal send_from_here
        with requests.Session() as session:
            send_from_here = discord.SyncWebhook.partial(api.webhook_id, TOKEN, session=session).send
            send_from_here('hi')

    send_from_here = None
    handler, logger = Handler(logging.WARNING), logging.getLogger('discord.webhook.sync')
    logger.addHandler(handler)
    api = WebhookAPI(Fault(limited(0.5)))  # Another program has used up the limit
    try:
        async with running(api):
            assert await in_thread(main) is None
    finally:
        handler.lock = None  # a hung thread holds it, and logging.shutdown would wait for it
        logger.removeHandler(handler)
    assert api.statuses == [429, 204, 204]
    refused, warned, _ = api.requests
    assert warned.at - refused.at >= 0.5
    assert 'is rate limited' in api.texts[0] and api.texts[1] == 'hi'


@both
@pytest.mark.asyncio
async def test_five_429s(kind):
    api = WebhookAPI(*[Fault(limited(0.05)) for _ in range(5)])
    async with running(api):
        error = await send(kind, api, 'hi')
    assert type(error) is discord.HTTPException and error.status == 429, repr(error)
    assert api.statuses == [429] * 5


@both
@pytest.mark.parametrize('body', [b'true', b'{"message": null}', b'{"errors": ["a"]}'])
@pytest.mark.asyncio
async def test_error_with_an_odd_body(kind, body):
    async with running(api := WebhookAPI(Fault((404, JSON, body)))):
        error = await send(kind, api, 'hi')
    assert type(error) is discord.NotFound, repr(error)


@both
@pytest.mark.asyncio
async def test_429_from_a_proxy(kind):
    async with running(api := WebhookAPI(Fault(HTML_429))):
        error = await send(kind, api, 'hi')
    assert type(error) is discord.HTTPException and error.text == HTML_429[2].decode(), repr(error)
    assert api.statuses == [429]


@both
@pytest.mark.asyncio
async def test_infinite_times(monkeypatch, kind):
    """The first message is delivered, the second one is refused, and neither holds up the next one."""
    monkeypatch.setattr(utils, '_from_json', json.loads)  # orjson refuses the second reply
    delivered = Fault((204, quota(0, 'inf'), None), after=True)
    refused = Fault((429, VIA, b'{"retry_after": 1e999}'))
    async with running(api := WebhookAPI(delivered, refused, limit=5)):
        assert await send(kind, api, '1') is None
        assert type(await send(kind, api, '2')) is discord.HTTPException
        assert await send(kind, api, '3') is None
    assert api.texts == ['1', '3']
    assert api.statuses == [204, 429, 204]


@both
@pytest.mark.asyncio
async def test_429_with_a_later_time_in_the_headers(kind):
    """The later one is for all requests of the limit. A program that waits for it hangs."""
    async with running(api := WebhookAPI(Fault(limited(0.1, quota(0, 3600))))):
        assert await send(kind, api, 'hi') is None
    first, second = api.requests
    assert second.at - first.at >= 0.1


@pytest.mark.asyncio
async def test_sync_timeout_after_the_headers():
    """The body of the first reply never arrives. The headers said that no requests are left."""

    def shorten_timeout(response, **kwargs):  # Called when the headers are there
        response.raw.connection.sock.settimeout(0.01)

    def main():
        with requests.Session() as session:
            webhook = discord.SyncWebhook.partial(api.webhook_id, TOKEN, session=session)
            session.hooks['response'].append(shorten_timeout)
            with pytest.raises(requests.ConnectionError):
                webhook.fetch()
            session.hooks['response'].clear()
            webhook.fetch()

    async with running(api := WebhookAPI(Fault(body_delay=3600), seconds=1)):
        assert await in_thread(main) is None
    first, second = api.requests
    assert api.statuses == [200, 200] and second.at - first.at >= 1


@pytest.mark.asyncio
async def test_get_is_repeated_after_a_reset():
    """aiohttp itself sends a GET twice, so the library sees one reset after two connections."""
    api = WebhookAPI(Fault('reset'), Fault('reset'))
    async with running(api), aiohttp.ClientSession() as session:
        webhook = discord.Webhook.partial(api.webhook_id, TOKEN, session=session)
        assert isinstance(await asyncio.wait_for(webhook.fetch(), 30), discord.Webhook)
    assert api.statuses == [None, None, 200]


@both
@pytest.mark.skipif(sys.platform == 'darwin', reason='on macOS, Webhook repeats a POST after a reset')
@pytest.mark.asyncio
async def test_post_after_a_reset(kind):
    """The server handled the POST, then the connection was reset. A retry would post the message twice.

    With the SelectorEventLoop on Windows, Webhook does that: a known limit.
    """
    loop = asyncio.new_event_loop()
    loop.close()
    async with running(api := WebhookAPI(Fault('reset', after=True))):
        error = await send(kind, api, 'hi')
    if kind == 'async' and sys.platform == 'win32' and isinstance(loop, asyncio.SelectorEventLoop):
        assert error is None and api.texts == ['hi', 'hi']
        return
    assert isinstance(error, aiohttp.ClientError if kind == 'async' else requests.ConnectionError), repr(error)
    assert api.texts == ['hi'] and api.statuses == [None]


lost_replies = pytest.mark.parametrize('how', ['drop', 'reset', 'cut'])


@both
@lost_replies
@pytest.mark.asyncio
async def test_edit_is_repeated_after_a_lost_reply(kind, how):
    """aiohttp itself doesn't send a PATCH twice, and requests repeats nothing."""
    if (kind, how) == ('sync', 'cut') and urllib3.__version__.startswith('1.'):
        pytest.skip("urllib3 1 doesn't tell that a body broke off")

    async def main():
        async with aiohttp.ClientSession() as session:
            webhook = discord.Webhook.partial(api.webhook_id, TOKEN, session=session)
            await webhook.edit_message(int(message_id), content='new')

    def sync_main():
        with requests.Session() as session:
            webhook = discord.SyncWebhook.partial(api.webhook_id, TOKEN, session=session)
            webhook.edit_message(int(message_id), content='new')

    async with running(api := WebhookAPI(limit=5)):
        assert await send(kind, api, 'old') is None
        (message_id,) = api.messages
        api.plans.append(Fault(how, after=True))
        assert await in_thread(sync_main if kind == 'sync' else lambda: asyncio.run(main())) is None
    assert api.texts == ['new'] and len(api.requests) == 3


@pytest.mark.parametrize('made', ['partial', 'from_url', 'own session'])
@pytest.mark.asyncio
async def test_webhook_goes_through_the_proxy_of_its_client(monkeypatch, made):
    """The fake server is the proxy. Nothing listens at the address of Discord, so a request around the proxy fails."""
    async with running(api := WebhookAPI(limit=5)):
        address = URL(discord.http.Route.BASE)
        monkeypatch.setattr(discord.http.Route, 'BASE', str(address.with_port(9)))
        auth = aiohttp.BasicAuth('bot', 'secret')
        # Without TLS, aiohttp 3.11.0 sends the login of the proxy only with the first request of a connection
        connector = aiohttp.TCPConnector(force_close=True)
        client = discord.Client(
            intents=discord.Intents.none(), proxy=str(address.origin()), proxy_auth=auth, connector=connector
        )
        async with client, aiohttp.ClientSession() as session:
            api.bots['token'] = '1'
            await client.login('token')
            api.requests.clear()
            if made == 'from_url':
                api.webhook(10**17, TOKEN)
                url = f'https://discord.com/api/webhooks/{10**17}/{TOKEN}'
                webhook = discord.Webhook.from_url(url, client=client)
            elif made == 'partial':
                webhook = discord.Webhook.partial(api.webhook_id, TOKEN, client=client)
            else:
                webhook = discord.Webhook.partial(api.webhook_id, TOKEN, client=client, session=session)
                with pytest.raises(aiohttp.ClientConnectorError):
                    await webhook.send('x')
                assert not api.requests
                return
            await webhook.send('x')
    (request,) = api.requests
    assert api.texts == ['x'] and request.headers['Proxy-Authorization'] == auth.encode()


# TLS without a certificate, so that no private key has to be here
ANONYMOUS = 'aNULL:@SECLEVEL=0'


class Connect:
    """A proxy on this computer. It answers CONNECT and then speaks TLS in Discord's place, in front of the fake server.

    If that one closes or resets a connection, the proxy does the same. With `refusal` it lets nobody through, and
    with None it can't be reached.
    """

    def __init__(self, refusal=b''):
        self.refusal = refusal
        self.connections = 0
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.maximum_version = ssl.TLSVersion.TLSv1_2
        self.tls.set_ciphers(ANONYMOUS)
        self.listener = socket.socket()
        self.listener.bind(('127.0.0.1', 0))
        self.url = f'http://127.0.0.1:{self.listener.getsockname()[1]}'
        if refusal is not None:
            self.listener.listen()
            threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:  # closed
                return
            self.connections += 1
            threading.Thread(target=self.serve, args=(client,), daemon=True).start()

    def serve(self, client):
        head = b''
        while b'\r\n\r\n' not in head:
            head += client.recv(65536)
        if self.refusal:
            client.sendall(self.refusal)
            client.close()
            return
        host, port = head.split()[1].decode().split(':')
        client.sendall(b'HTTP/1.1 200 OK\r\n\r\n')
        client = self.tls.wrap_socket(client, server_side=True)
        with client, socket.create_connection((host, int(port))) as discord_side:
            try:
                while True:
                    ready, _, _ = select.select([client, discord_side], [], [])
                    source, target = (client, discord_side) if client in ready else (discord_side, client)
                    if not (data := source.recv(65536)):  # larger than a TLS record, so nothing stays in the buffer
                        break
                    target.sendall(data)
            except ConnectionResetError:
                client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('HH' if os.name == 'nt' else 'ii', 1, 0))
            except OSError:
                pass


class AnonymousTLS(requests.adapters.HTTPAdapter):
    def proxy_manager_for(self, proxy, **kwargs):
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        tls.check_hostname = False
        tls.verify_mode = ssl.CERT_NONE
        tls.maximum_version = ssl.TLSVersion.TLSv1_2
        tls.set_ciphers(ANONYMOUS)
        return super().proxy_manager_for(proxy, ssl_context=tls, **kwargs)


def edit_through(proxy, api, message_id):
    """Edits a message with a SyncWebhook behind the proxy."""
    with requests.Session() as session:
        session.trust_env = session.verify = False
        session.mount('https://', AnonymousTLS())
        session.proxies = {'https': proxy}
        webhook = discord.SyncWebhook.partial(api.webhook_id, TOKEN, session=session)
        webhook.edit_message(message_id, content='new')


@pytest.mark.filterwarnings('ignore:Unverified HTTPS request')
@lost_replies
@pytest.mark.asyncio
async def test_sync_edit_through_a_proxy_is_repeated_after_a_lost_reply(monkeypatch, how):
    """urllib3 reports the lost connection as one to the proxy that failed."""
    if how == 'cut' and urllib3.__version__.startswith('1.'):
        pytest.skip("urllib3 1 doesn't tell that a body broke off")
    proxy = Connect()
    async with running(api := WebhookAPI(limit=5)):
        assert await send('sync', api, 'old') is None
        (message_id,) = api.messages
        monkeypatch.setattr(discord.http.Route, 'BASE', discord.http.Route.BASE.replace('http:', 'https:'))
        api.plans.append(Fault(how, after=True))
        with proxy.listener:
            assert await in_thread(lambda: edit_through(proxy.url, api, int(message_id))) is None
    assert api.texts == ['new'] and len(api.requests) == 3 and proxy.connections == 2


@pytest.mark.filterwarnings('ignore:Unverified HTTPS request')
@pytest.mark.parametrize(
    'refusal', [b'HTTP/1.1 407 Proxy Authentication Required\r\n\r\n', b'HTTP/1.1 502 Bad Gateway\r\n\r\n', None]
)
@pytest.mark.asyncio
async def test_sync_edit_without_a_way_through_the_proxy_is_not_repeated(monkeypatch, refusal):
    """The proxy refuses the connection, or can't be reached."""
    proxy = Connect(refusal)
    async with running(api := WebhookAPI()):
        monkeypatch.setattr(discord.http.Route, 'BASE', discord.http.Route.BASE.replace('http:', 'https:'))
        with proxy.listener, mock.patch('discord.webhook.sync.time.sleep') as sleep:
            error = await in_thread(lambda: edit_through(proxy.url, api, 1))
    assert isinstance(error, requests.exceptions.ProxyError)
    assert proxy.connections == (refusal is not None) and not sleep.called


@both
@pytest.mark.parametrize('application', [None, '7'])
@pytest.mark.asyncio
async def test_edit_removes_the_view(kind, application):
    """Discord ignores the components of a webhook without an application, unless the request says to respect them."""

    async def main():
        async with aiohttp.ClientSession() as session:
            webhook = discord.Webhook.partial(api.webhook_id, TOKEN, session=session)
            message = await webhook.send('hi', view=link(), wait=True)
            shown.append(components())
            await webhook.edit_message(message.id, content='new')
            shown.append(components())
            await webhook.edit_message(message.id, view=None)

    def sync_main():
        with requests.Session() as session:
            webhook = discord.SyncWebhook.partial(api.webhook_id, TOKEN, session=session)
            message = webhook.send('hi', view=link(), wait=True)
            shown.append(components())
            webhook.edit_message(message.id, content='new')
            shown.append(components())
            webhook.edit_message(message.id, view=None)

    def link():
        return discord.ui.View().add_item(discord.ui.Button(label='link', url='https://example.com'))

    def components():
        (message,) = api.messages.values()
        return len(message['components'])

    shown = []
    async with running(api := WebhookAPI(limit=5)):
        api.hooks[str(api.webhook_id)]['application_id'] = application
        assert await in_thread(sync_main if kind == 'sync' else lambda: asyncio.run(main())) is None
    assert shown == [1, 1]  # An edit without a view keeps the button
    assert components() == 0
