"""Behavior that works today and that a fix must keep. Every test passes on the code as written."""

from __future__ import annotations

import asyncio
import gc
import threading
import weakref

import aiohttp
import discord
import pytest
import requests
from aiohttp.client_reqrep import ConnectionKey
from discord.webhook.async_ import AsyncWebhookAdapter, async_context
from test_webhook_ratelimit import (  # noqa: F401
    BODY,
    OK,
    TOKEN,
    FakeSession,
    FakeSyncSession,
    fake_time,
    fetch,
    in_thread,
    limited,
    quota,
    resetting_server,
    run,
    sync_webhook,
)


def test_handled_post_is_not_repeated_async(resetting_server):  # noqa: F811
    """The server handled the POST, then the connection was reset. A retry would post the message twice.

    True for the default event loops of Linux and Windows. On macOS the code as written repeats it.
    """
    server = resetting_server(resets=1)

    async def main():
        async with aiohttp.ClientSession() as session:
            await async_context.get().execute_webhook(5, TOKEN, session=session, payload={'content': 'hi'})

    try:
        asyncio.run(main())
    except aiohttp.ClientError:
        pass
    assert [method for method, _ in server.handled] == ['POST']


@run
async def test_failed_connect_is_not_repeated():
    """A POST that ends in a connect error may still have been handled.

    The server can answer with a redirect, and then the connection to the new address fails.
    """
    key = ConnectionKey('discord.com', 443, True, True, None, None, None)
    error = aiohttp.ClientConnectorError(key, ConnectionResetError(104, 'Connection reset by peer'))
    error.__cause__ = ConnectionResetError(104, 'Connection reset by peer')
    session = FakeSession(error, OK)
    with pytest.raises(aiohttp.ClientConnectorError):
        await async_context.get().execute_webhook(1, TOKEN, session=session, payload={'content': 'hi'})


@run
async def test_unrelated_error_is_not_repeated():
    """An error that is only raised near a reset is not a reset, and a cause may be the error itself."""
    unrelated = FileNotFoundError(2, 'certificate file unavailable')
    unrelated.__context__ = ConnectionResetError(104, 'Connection reset by peer')
    circular = aiohttp.ClientOSError(1, 'unreachable')
    circular.__cause__ = circular
    for error in (unrelated, circular):
        with pytest.raises(type(error)):
            await fetch(FakeSession(error, OK))


ODD_HEADERS = [{'X-Ratelimit-Reset-After': 'inf'}, {'X-Ratelimit-Reset-After': 'soon'}, {'X-Ratelimit-Reset': '1e18'}, {}]


@pytest.mark.parametrize('headers', ODD_HEADERS, ids=str)
def test_429_with_odd_header_is_retried(monkeypatch, headers):
    """The headers of a 429 are not read today. If a fix reads them, an odd one must not become an error."""
    reply = limited(1, {'Content-Type': 'application/json', 'X-Ratelimit-Remaining': '0', **headers})

    @run
    async def main():
        session = FakeSession(reply, OK)
        await asyncio.wait_for(fetch(session), 60)
        assert 1 <= session.sent[1] < 1.1

    main()
    fake_time(monkeypatch)
    assert isinstance(in_thread(sync_webhook(FakeSyncSession(reply, OK)).fetch), discord.SyncWebhook)


@pytest.mark.parametrize('close', [True, False])
def test_abandoned_loop_is_freed(close):
    """The adapter lives as long as the process. It must not keep a loop alive, not even an unclosed one."""
    token = async_context.set(AsyncWebhookAdapter())
    loop = asyncio.new_event_loop()
    ref = weakref.ref(loop)
    try:
        # Two calls: the second one has to wait, which ties the lock to the loop.
        async def main():
            await asyncio.gather(*(fetch(FakeSession((200, quota(4), BODY))) for _ in range(2)))
            task = asyncio.ensure_future(fetch(FakeSession((200, quota(0, 60), BODY))))
            await asyncio.sleep(0.1)
            return task.done()

        loop.run_until_complete(main())
        if close:
            loop.close()
        del loop
        gc.collect()
        assert ref() is None
    finally:
        async_context.reset(token)


def test_handled_post_is_not_repeated_sync(monkeypatch, resetting_server):  # noqa: F811
    fake_time(monkeypatch)
    server = resetting_server(resets=1)
    result = in_thread(lambda: sync_webhook(requests.Session()).send('hi'))
    assert isinstance(result, requests.ConnectionError)
    assert [method for method, _ in server.handled] == ['POST']


def test_hook_may_wait_for_another_thread():
    """Threads don't share the lock. So code inside a request can wait for a thread that sends too."""

    class Session(FakeSyncSession):
        def request(self, *args, **kwargs):
            if not self.sent:
                self.sent.append(None)
                worker = threading.Thread(target=webhook.fetch, daemon=True)
                worker.start()
                worker.join()
            return super().request(*args, **kwargs)

    webhook = sync_webhook(Session(OK, OK))
    assert isinstance(in_thread(webhook.fetch), discord.SyncWebhook)
