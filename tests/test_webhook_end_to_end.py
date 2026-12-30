"""Sends webhook messages with real aiohttp and requests sessions to a webhook API on 127.0.0.1, with the real clock."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import threading

import aiohttp
import pytest
import requests

import discord
from discord import utils
from fake_webhooks import BODY, HTML_429, JSON, TOKEN, WebhookServer, in_thread, limited, quota, sync_webhook

both = pytest.mark.parametrize('kind', ['async', 'sync'])


def send(kind, server, *texts):
    """A program that sends messages one after the other. Returns None, its error, or 'HANG'."""

    async def main():
        async with aiohttp.ClientSession() as session:
            webhook = discord.Webhook.partial(server.webhook_id, TOKEN, session=session)
            for text in texts:
                await webhook.send(text)

    def sync_main():
        with requests.Session() as session:
            webhook = sync_webhook(session, server.webhook_id)
            for text in texts:
                webhook.send(text)

    return in_thread(sync_main if kind == 'sync' else lambda: asyncio.run(main()))


@both
def test_messages_keep_to_the_limit(kind):
    """In one program, and with a new thread and event loop for each message."""
    with WebhookServer(limit=2, window=0.3) as server:
        assert send(kind, server, '1', '2', '3') is None
        for text in '456':
            assert send(kind, server, text) is None
    assert server.messages == list('123456')
    assert server.statuses == [200] * 6


def test_simultaneous_messages_keep_to_the_limit():
    async def main():
        async with aiohttp.ClientSession() as session:
            webhook = discord.Webhook.partial(server.webhook_id, TOKEN, session=session)
            await asyncio.gather(*(webhook.send(text) for text in '123456'))

    with WebhookServer(limit=2, window=0.3) as server:
        assert in_thread(lambda: asyncio.run(main())) is None
    assert server.messages == list('123456')
    assert server.statuses == [200] * 6


@both
def test_send_returns_before_the_limit_resets(kind):
    with WebhookServer(window=3600) as server:  # A send that waits for the reset is a 'HANG'
        assert send(kind, server, 'hi') is None


def test_timeout_of_a_delivered_message():
    """The timeout is shorter than the limit. The message was delivered, so it is no error, and the next one gets its turn."""

    async def main():
        async with aiohttp.ClientSession() as session:
            webhook = discord.Webhook.partial(server.webhook_id, TOKEN, session=session)
            first = asyncio.create_task(webhook.send('1'))
            while not server.messages:
                await asyncio.sleep(0.005)
            second = asyncio.create_task(webhook.send('2'))
            await asyncio.wait_for(first, 3)
            await second

    with WebhookServer(window=4) as server:
        assert in_thread(lambda: asyncio.run(main())) is None
    assert server.messages == ['1', '2']


def test_threads_with_event_loops_share_a_webhook():
    results = []
    with WebhookServer(limit=2, window=0.3, latency=0.1) as server:
        threads = [threading.Thread(target=lambda: results.append(send('async', server, *'123'))) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert results == [None, None]
    assert sorted(server.messages) == list('112233')


def test_log_handler_reports_its_own_limit():
    """The library warns that the webhook is limited, and a logging handler sends the warning to that webhook."""

    class Handler(logging.Handler):
        def emit(self, record):
            send_from_here(self.format(record))

    def main():
        nonlocal send_from_here
        with requests.Session() as session:
            send_from_here = sync_webhook(session, server.webhook_id).send
            send_from_here('hi')

    send_from_here = None
    handler, logger = Handler(logging.WARNING), logging.getLogger('discord.webhook.sync')
    logger.addHandler(handler)
    try:
        with WebhookServer(limited(0.5)) as server:  # Another program has used up the limit
            result = in_thread(main)
    finally:
        handler.lock = None  # a hung thread holds it, and logging.shutdown would wait for it
        logger.removeHandler(handler)
    assert result is None
    assert server.statuses == [429, 200, 200]
    (_, _, refused), (_, _, warned), _ = server.requests
    assert warned - refused >= 0.5
    assert 'is rate limited' in server.messages[0] and server.messages[1] == 'hi'


@both
def test_five_429s(kind):
    with WebhookServer(*[limited(0.05)] * 5) as server:
        error = send(kind, server, 'hi')
    assert type(error) is discord.HTTPException and error.status == 429, repr(error)


@both
@pytest.mark.parametrize('body', ['true', '{"message": null}', '{"errors": ["a"]}'])
def test_error_with_an_odd_body(kind, body):
    with WebhookServer((404, JSON, body)) as server:
        error = send(kind, server, 'hi')
    assert type(error) is discord.NotFound, repr(error)


@both
def test_429_from_a_proxy(kind):
    with WebhookServer(HTML_429) as server:
        error = send(kind, server, 'hi')
    assert type(error) is discord.HTTPException and error.text == HTML_429[2], repr(error)


@both
def test_infinite_times(monkeypatch, kind):
    """The first message is delivered, the second one is refused, and neither holds up the next one."""
    monkeypatch.setattr(utils, '_from_json', json.loads)  # orjson refuses the second reply
    endless_429 = 429, {**JSON, 'Via': '1.1 google'}, '{"retry_after": 1e999}'
    with WebhookServer((200, quota(0, 'inf'), BODY), endless_429) as server:
        assert send(kind, server, '1') is None
        assert type(send(kind, server, '2')) is discord.HTTPException
        assert send(kind, server, '3') is None
    assert server.messages == ['1', '3']


@both
def test_429_with_a_later_time_in_the_headers(kind):
    with WebhookServer(limited(0.1, quota(0, 0.6))) as server:
        assert send(kind, server, 'hi') is None
    (_, _, first), (_, _, second) = server.requests
    assert second - first >= 0.6


def test_get_is_repeated_after_a_reset():
    """aiohttp itself sends a GET twice, so the library sees one reset after two connections."""

    async def main():
        async with aiohttp.ClientSession() as session:
            return await discord.Webhook.partial(server.webhook_id, TOKEN, session=session).fetch()

    with WebhookServer(None, None) as server:
        result = in_thread(lambda: asyncio.run(main()))
    assert isinstance(result, discord.Webhook), repr(result)
    assert server.statuses == [None, None, 200]


@both
@pytest.mark.skipif(sys.platform == 'darwin', reason='on macOS, Webhook repeats a POST after a reset')
def test_post_after_a_reset(kind):
    """The server handled the POST, then the connection was reset. A retry would post the message twice.

    With the SelectorEventLoop on Windows, Webhook does that: a known limit.
    """
    loop = asyncio.new_event_loop()
    loop.close()
    with WebhookServer(None) as server:
        error = send(kind, server, 'hi')
    if kind == 'async' and sys.platform == 'win32' and isinstance(loop, asyncio.SelectorEventLoop):
        assert error is None and server.statuses == [None, 200]
        return
    assert isinstance(error, aiohttp.ClientError if kind == 'async' else requests.ConnectionError), repr(error)
    assert server.statuses == [None]
