"""Behavior that works today and that a fix must keep. Every test passes on the code as written."""

from __future__ import annotations

import asyncio
import gc
import threading
import time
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
    FakeResponse,
    FakeSession,
    FakeSyncSession,
    fake_time,
    fetch,
    in_thread,
    interrupt_once,
    limited,
    quota,
    resetting_server,
    run,
    sync_response,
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


class Discord:
    """One request per 0.3 s. Works as an async and as a sync session, and counts the 429s it had to send."""

    def __init__(self):
        self.reset, self.limited = 0.0, 0

    def reply(self):
        now = time.monotonic()
        left = self.reset - now
        if left > 0:
            self.limited += 1
            return limited(left, quota(0, left))
        self.reset = now + 0.3
        return 200, quota(0, 0.3), BODY

    def request(self, *args, **kwargs):
        return FakeResponse(*self.reply())


class SyncDiscord(Discord, requests.Session):
    def __init__(self):
        requests.Session.__init__(self)
        Discord.__init__(self)

    def request(self, *args, **kwargs):
        return sync_response(*self.reply())


@pytest.mark.parametrize('threads', [False, True], ids=['one thread', 'a thread per message'])
def test_one_loop_per_message(threads):
    """asyncio.run() for each message. The end of a loop must not make the program forget the limit."""
    session = Discord()
    for _ in range(4):
        if threads:
            assert isinstance(in_thread(lambda: asyncio.run(fetch(session, 6))), dict)
        else:
            asyncio.run(fetch(session, 7))
    assert session.limited == 0


def test_one_thread_per_message():
    session = SyncDiscord()
    for _ in range(4):
        assert isinstance(in_thread(sync_webhook(session).fetch), discord.SyncWebhook)
    assert session.limited == 0


@pytest.mark.parametrize('kind', [KeyboardInterrupt, SystemExit])
def test_interrupt_after_429_is_prompt(monkeypatch, kind):
    """Ctrl-C, or sys.exit() in a signal handler, during the wait after a 429."""
    now = fake_time(monkeypatch, interrupt_once(kind))
    assert isinstance(in_thread(sync_webhook(FakeSyncSession(limited(86400), OK)).fetch), kind)
    assert now[0] == 100


@pytest.mark.parametrize(
    'body, text',
    [
        ('no json', 'no json'),
        ('', ''),
        ({'code': 10015, 'message': 'Unknown Webhook'}, 'Unknown Webhook'),
        ({'code': 0}, ''),
        (
            {
                'code': 50035,
                'message': 'Invalid Form Body',
                'errors': {
                    'content': {'_errors': [{'code': 'A', 'message': 'Too long.'}, {'code': 'B', 'message': 'Bad.'}]},
                    'embeds': {'0': {'title': {'_errors': [{'code': 'C', 'message': 'Required.'}]}}},
                },
            },
            'Invalid Form Body\nIn content: Too long. Bad.\nIn embeds.0.title: Required.',
        ),
    ],
    ids=['text', 'empty', 'message', 'only a code', 'errors'],
)
def test_text_of_normal_errors(body, text):
    error = discord.HTTPException(FakeResponse(400, {}, ''), body)  # type: ignore
    code = body.get('code', 0) if isinstance(body, dict) else 0
    assert (error.text, error.code) == (text, code)
    assert str(error) == f'400 fake (error code: {code})' + (f': {text}' if text else '')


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
