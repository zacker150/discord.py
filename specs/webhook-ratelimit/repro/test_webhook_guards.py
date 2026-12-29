"""Behavior that works today and that a fix must keep. Every test passes on the code as written."""

from __future__ import annotations

import asyncio
import threading

import aiohttp
import discord
import requests
from discord.webhook.async_ import async_context
from test_webhook_ratelimit import (  # noqa: F401
    OK,
    TOKEN,
    FakeSyncSession,
    fake_time,
    in_thread,
    resetting_server,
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
