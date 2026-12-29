"""Reproductions for specs/webhook-ratelimit. Only the network is fake.

Every test states the CORRECT behavior, so every test fails on the code as written.
Run: .venv/Scripts/python -m pytest -q specs/webhook-ratelimit/repro
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import json
import logging
import os
import socket
import struct
import threading
import time
import types

import aiohttp
import pytest
import requests
from multidict import CIMultiDict

import discord
from discord.webhook import sync as sync_module
from discord.webhook.async_ import AsyncWebhookAdapter, async_context

TOKEN = 'a' * 68
JSON = {'Content-Type': 'application/json'}


def quota(remaining, reset_after=0.0):
    return {**JSON, 'X-Ratelimit-Remaining': str(remaining), 'X-Ratelimit-Reset-After': str(reset_after)}


def limited(retry_after):
    return 429, {**JSON, 'Via': '1.1 google'}, json.dumps({'retry_after': retry_after, 'message': 'slow down'})


BODY = json.dumps({'id': '1', 'type': 1, 'token': TOKEN})
OK = (200, quota(4), BODY)
HTML_429 = (429, {'Content-Type': 'text/html', 'Via': '1.1 google'}, '<html>slow down</html>')


# -- async helpers


class Hang(Exception):
    """The event loop has nothing left to run and no timer to wait for."""


class VirtualLoop(asyncio.SelectorEventLoop):
    """An event loop whose clock jumps to the next timer. Runs instantly and detects a hang exactly."""

    def __init__(self):
        super().__init__()
        self.now = 0.0
        select = self._selector.select

        def virtual_select(timeout=None):
            events = select(0)
            if not events:
                if timeout is None:
                    raise Hang
                self.now += timeout
            return events

        self._selector.select = virtual_select

    def time(self):
        return self.now


def run(main):
    """Runs an async test on a fresh adapter and a virtual clock."""

    @functools.wraps(main)
    def wrapper():
        def body():
            async_context.set(AsyncWebhookAdapter())
            loop = VirtualLoop()
            try:
                loop.run_until_complete(main())
            finally:
                loop.close()

        contextvars.Context().run(body)

    return wrapper


class FakeResponse:
    reason = 'fake'

    def __init__(self, status, headers, body, body_delay=0.0):
        self.status, self.body, self.body_delay = status, body, body_delay
        self.headers = CIMultiDict(headers)

    async def text(self, encoding=None):
        await asyncio.sleep(self.body_delay)
        return self.body

    async def __aenter__(self):
        await asyncio.sleep(0.01)
        return self

    async def __aexit__(self, *args):
        pass


class FakeSession:
    """Answers the n-th request with the n-th reply, and records when each request was sent."""

    def __init__(self, *replies):
        self.replies, self.sent = list(replies), []

    def request(self, method, url, **kwargs):
        self.sent.append(asyncio.get_running_loop().time())
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return FakeResponse(*reply)


def fetch(session, webhook_id=1):
    # A plain GET on the webhook: the shortest path into AsyncWebhookAdapter.request.
    return async_context.get().fetch_webhook_with_token(webhook_id, TOKEN, session=session)


# -- sync helpers


class FakeSyncSession(requests.Session):
    def __init__(self, *replies):
        super().__init__()
        self.replies, self.sent, self.lock = list(replies), [], threading.Lock()

    def request(self, method, url, **kwargs):
        with self.lock:
            self.sent.append(time.monotonic())
            reply = self.replies.pop(0)
        return sync_response(*reply)


def sync_response(status, headers, body):
    response = requests.Response()  # the real class: its truth value matters
    response.status_code = status
    response.headers.update(headers)
    response._content = body.encode()
    return response


def sync_webhook(session):
    return discord.SyncWebhook.partial(1, TOKEN, session=session)


def in_thread(func, timeout=5.0):
    """Runs func in a fresh thread. Returns its result or exception, or 'HANG'."""
    box = ['HANG']

    def run():
        try:
            box[0] = func()
        except BaseException as exc:
            box[0] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(timeout)
    return box[0]


def fake_time(monkeypatch, sleep=lambda delay: None):
    """Replaces the clock of the sync adapter. A sleep moves it forward."""
    now = [100.0]

    def fake_sleep(delay):
        if delay < 0:
            raise ValueError('sleep length must be non-negative')
        if delay:
            sleep(delay)
        now[0] += delay

    clock = types.SimpleNamespace(sleep=fake_sleep, monotonic=lambda: now[0], time=lambda: now[0])
    monkeypatch.setattr(sync_module, 'time', clock)


# -- LeakedLock


@run
async def test_leaked_lock_waiter():
    """A timeout during the deferred delay must not strand the next sender."""
    session = FakeSession((200, quota(0, 5), BODY), OK)
    first = asyncio.create_task(asyncio.wait_for(fetch(session), 1))
    await asyncio.sleep(0.5)
    second = asyncio.create_task(fetch(session))
    await asyncio.wait([first])
    await second  # Hang


@run
async def test_leaked_lock_retry_in_except():
    """No other sender: the live exception alone keeps the locked lock in the weak dictionary."""
    session = FakeSession((200, quota(0, 5), BODY), OK)
    task = asyncio.create_task(fetch(session))
    await asyncio.sleep(1)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        await fetch(session)  # Hang


def test_leaked_lock_sync(monkeypatch):
    """Ctrl-C during the deferred delay, then a goodbye message from the except block."""
    session = FakeSyncSession((200, quota(0, 5), BODY), OK)

    def interrupted(delay):
        raise KeyboardInterrupt

    fake_time(monkeypatch, interrupted)

    def main():
        webhook = sync_webhook(session)
        try:
            webhook.fetch()
        except KeyboardInterrupt:
            webhook.fetch()
        return 'said goodbye'

    assert in_thread(main) == 'said goodbye'


# -- ForgottenDelay


@run
async def test_forgotten_delay():
    """The sender told to wait gives up: the next sender must still wait."""
    session = FakeSession(limited(5), OK)
    first = asyncio.create_task(asyncio.wait_for(fetch(session), 1))
    await asyncio.sleep(0.5)
    second = asyncio.create_task(fetch(session))
    await asyncio.wait([first])
    await second
    assert session.sent[1] - session.sent[0] >= 5


# -- RetryBeforeReset / StaleDelay


@run
async def test_retry_before_reset():
    session = FakeSession((500, quota(0, 5), BODY), OK)
    await fetch(session)
    assert session.sent[1] - session.sent[0] >= 5


@run
async def test_stale_delay():
    """The reported reset passes during the 1 s retry backoff, so nothing is left to wait for."""
    session = FakeSession((500, quota(0, 0.8), BODY), OK)
    await fetch(session)
    assert asyncio.get_running_loop().time() - session.sent[1] < 0.1


# -- HeadersAfterBody


@run
async def test_headers_after_body():
    """The used-up quota is in the headers. A timeout while the body arrives must not lose it."""
    session = FakeSession((200, quota(0, 5), BODY, 60), OK)
    first = asyncio.create_task(asyncio.wait_for(fetch(session), 1))
    await asyncio.sleep(0.5)
    second = asyncio.create_task(fetch(session))
    await asyncio.wait([first])
    await second
    assert session.sent[1] - session.sent[0] >= 5


# -- Text429


@run
async def test_text_429_async():
    with pytest.raises(discord.HTTPException):
        await fetch(FakeSession(HTML_429))


def test_text_429_sync(monkeypatch):
    fake_time(monkeypatch)
    assert isinstance(in_thread(sync_webhook(FakeSyncSession(HTML_429)).fetch), discord.HTTPException)


# -- FalsyResponse


@pytest.mark.parametrize(
    'reply, expected', [((503, JSON, '{}'), discord.DiscordServerError), (limited(1), discord.HTTPException)]
)
def test_falsy_response(monkeypatch, reply, expected):
    fake_time(monkeypatch)
    result = in_thread(sync_webhook(FakeSyncSession(*[reply] * 5)).fetch)
    assert isinstance(result, expected), repr(result)


# -- ResetErrno / ResetWrapped: a real local server that resets the first connection


HTTP_OK = (
    f'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(BODY)}\r\nConnection: close\r\n\r\n{BODY}'
).encode()


@pytest.fixture
def resetting_server(monkeypatch):
    server = socket.create_server(('127.0.0.1', 0))
    connections = []

    def serve():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            connections.append(conn)
            # Read the whole request: closing with unread data would cause another reset.
            request = conn.makefile('rb')
            length = 0
            for line in iter(request.readline, b'\r\n'):
                if line.lower().startswith(b'content-length:'):
                    length = int(line.split(b':')[1])
            request.read(length)
            request.close()
            if len(connections) == 1:
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('HH' if os.name == 'nt' else 'ii', 1, 0))
            else:
                conn.sendall(HTTP_OK)
            conn.close()

    threading.Thread(target=serve, daemon=True).start()
    monkeypatch.setattr(discord.http.Route, 'BASE', f'http://127.0.0.1:{server.getsockname()[1]}')
    yield connections
    server.close()


def test_reset_errno_real(resetting_server):
    """Linux reports errno 104, the default Windows loop errno 22. Neither is in the list.

    This is a POST, like sending a message: aiohttp itself retries a GET once.
    """

    async def main():
        async with aiohttp.ClientSession() as session:
            await async_context.get().execute_webhook(4, TOKEN, session=session, payload={'content': 'hi'})

    asyncio.run(main())
    assert len(resetting_server) == 2


@run
async def test_reset_errno_104():
    """The same on any platform, with Linux's number."""
    session = FakeSession(aiohttp.ClientOSError(104, 'Connection reset by peer'), OK)
    await fetch(session)
    assert len(session.sent) == 2


def test_reset_wrapped(monkeypatch, resetting_server):
    fake_time(monkeypatch)
    result = in_thread(lambda: sync_webhook(requests.Session()).send('hi'), timeout=8)
    assert len(resetting_server) == 2, f'{result!r}, errno={getattr(result, "errno", None)}'


# -- CrossLoopLock: threads, each with its own event loop and session, and one webhook


def cross_loop(webhook_id, loops):
    """The first loop holds the lock for 1 s while the others start. Returns the results."""
    results = ['HANG'] * loops
    # The reply takes 1 s of real time: these loops have the real clock.
    sessions = [FakeSession((200, quota(4), BODY, 1.0)) for _ in range(loops)]

    def loop_thread(n):
        try:
            results[n] = asyncio.run(fetch(sessions[n], webhook_id))['type']
        except Exception as exc:
            results[n] = exc

    threads = [threading.Thread(target=loop_thread, args=(n,), daemon=True) for n in range(loops)]
    for thread in threads:
        thread.start()
        time.sleep(0.2)
    for thread in threads:
        thread.join(4)
    return results


def test_cross_loop_hang():
    assert cross_loop(2, loops=2) == [1, 1]


def test_cross_loop_error():
    assert cross_loop(3, loops=3) == [1, 1, 1]


# -- PerThreadLocks


def test_per_thread_locks_early_send(monkeypatch):
    """Thread 1 learns that the quota is used up. Thread 2 must wait for the reset."""
    reset, sleeping, early = threading.Event(), threading.Event(), []

    def sleep(delay):
        sleeping.set()
        reset.wait()

    fake_time(monkeypatch, sleep)

    class Session(FakeSyncSession):
        def request(self, *args, **kwargs):
            early.append(sleeping.is_set() and not reset.is_set())
            return super().request(*args, **kwargs)

    session = Session((200, quota(0, 5), BODY), OK)
    threads = [threading.Thread(target=sync_webhook(session).fetch, daemon=True) for _ in range(2)]
    threads[0].start()
    assert sleeping.wait(5)
    threads[1].start()
    threads[1].join(1)
    reset.set()
    for thread in threads:
        thread.join(5)
    assert early == [False, False]


def test_per_thread_locks_lose_messages():
    """A webhook with 2 requests per 0.25 s and 20 threads: nobody may lose a message."""
    window, permits, senders = 0.25, 2, 20
    guard, used, start = threading.Lock(), {}, time.monotonic()

    class Server(requests.Session):
        def request(self, method, url, **kwargs):
            with guard:
                now = time.monotonic() - start
                slot = int(now / window)
                used[slot] = used.get(slot, 0) + 1
                left = (slot + 1) * window - now + 0.02
                if used[slot] > permits:
                    return sync_response(*limited(left))
                return sync_response(200, quota(permits - used[slot], left), BODY)

    results, server = [], Server()

    def send():
        try:
            results.append(sync_webhook(server).fetch())
        except Exception as exc:
            results.append(exc)

    threads = [threading.Thread(target=send, daemon=True) for _ in range(senders)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    lost = [r for r in results if isinstance(r, Exception)]
    assert len(results) == senders and not lost, f'{len(lost)} of {senders} lost: {lost[:1]!r}'


# -- LogUnderLock


def test_log_under_lock(monkeypatch):
    """A logging handler that posts warnings to the webhook must not hang the request that logs one."""
    fake_time(monkeypatch)
    session = FakeSyncSession(limited(1), OK, OK)
    webhook = sync_webhook(session)

    class WebhookHandler(logging.Handler):
        def emit(self, record):
            webhook.fetch()

    handler = WebhookHandler(logging.WARNING)
    logger = logging.getLogger('discord')
    logger.addHandler(handler)
    try:
        result = in_thread(webhook.fetch)
    finally:
        handler.lock = None  # the hung thread holds it, and logging.shutdown would wait for it
        logger.removeHandler(handler)
    assert result != 'HANG'
