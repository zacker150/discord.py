"""Reproductions for specs/webhook-ratelimit. Only the network is fake.

Every test states the CORRECT behavior, so every test fails on the code as written.
test_webhook_guards.py has the opposite: behavior that works today and that a fix must keep.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import json
import logging
import math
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
from discord.webhook import async_ as async_module, sync as sync_module
from discord.webhook.async_ import AsyncWebhookAdapter, async_context

TOKEN = 'a' * 68
JSON = {'Content-Type': 'application/json'}


def quota(remaining, reset_after=0.0):
    return {**JSON, 'X-Ratelimit-Remaining': str(remaining), 'X-Ratelimit-Reset-After': str(reset_after)}


def limited(retry_after, headers=JSON):
    return 429, {**headers, 'Via': '1.1 google'}, json.dumps({'retry_after': retry_after, 'message': 'slow down'})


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


def monotonic():
    """The virtual clock inside a VirtualLoop, the real one elsewhere."""
    loop = asyncio._get_running_loop()
    return loop.time() if isinstance(loop, VirtualLoop) else time.monotonic()


async_module.time = types.SimpleNamespace(monotonic=monotonic)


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
    return now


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
    """Ctrl-C while the program waits for the limit, then a goodbye message from the except block."""
    session = FakeSyncSession((200, quota(0, 5), BODY), OK)
    interrupts = [KeyboardInterrupt]

    def interrupted(delay):
        if interrupts:
            raise interrupts.pop()

    fake_time(monkeypatch, interrupted)

    def main():
        webhook = sync_webhook(session)
        try:
            webhook.fetch()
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


def test_forgotten_delay_sync(monkeypatch):
    """Ctrl-C ends the wait after a 429. The next request must still wait."""
    now = fake_time(monkeypatch, interrupt_once(KeyboardInterrupt))
    session = FakeSyncSession(limited(5), OK)

    def main():
        webhook = sync_webhook(session)
        try:
            webhook.fetch()
        except KeyboardInterrupt:
            webhook.fetch()

    in_thread(main)
    assert now[0] == 105


def interrupt_once(kind):
    interrupts = [kind]

    def sleep(delay):
        if interrupts:
            raise interrupts.pop()

    return sleep


# -- LateInterrupt: the first reply says "0 requests left", and the interrupt comes in the 1 s backoff


@run
async def test_late_interrupt_async():
    task = asyncio.create_task(fetch(FakeSession((500, quota(0, 60), BODY), OK)))
    await asyncio.sleep(0.5)
    task.cancel()
    await asyncio.wait([task])
    assert asyncio.get_running_loop().time() < 1


@pytest.mark.parametrize('kind', [KeyboardInterrupt, SystemExit])
def test_late_interrupt_sync(monkeypatch, kind):
    now = fake_time(monkeypatch, interrupt_once(kind))
    result = in_thread(sync_webhook(FakeSyncSession((500, quota(0, 60), BODY), OK)).fetch)
    assert isinstance(result, kind)
    assert now[0] == 100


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


# -- LimitHeaderLost


@pytest.mark.parametrize('status', [200, 429])
def test_limit_header_lost_async(status):
    """The headers say that the quota is used up. A timeout while the body arrives must not lose it."""

    @run
    async def main():
        headers = {**quota(0, 5), 'Via': '1.1 google'}
        body = BODY if status == 200 else limited(5)[2]
        session = FakeSession((status, headers, body, 60), OK)
        first = asyncio.create_task(asyncio.wait_for(fetch(session), 1))
        await asyncio.sleep(0.5)
        second = asyncio.create_task(fetch(session))
        await asyncio.wait([first])
        await second
        assert session.sent[1] - session.sent[0] >= 5

    main()


def test_limit_header_lost_sync(monkeypatch):
    """A 429 that is not retried says that the quota is used up. The next request must wait."""
    now, waited = fake_time(monkeypatch), []

    class Session(FakeSyncSession):
        def request(self, *args, **kwargs):
            waited.append(now[0] - 100)
            return super().request(*args, **kwargs)

    headers = {**HTML_429[1], 'X-Ratelimit-Remaining': '0', 'X-Ratelimit-Reset-After': '5'}
    webhook = sync_webhook(Session((429, headers, HTML_429[2]), OK))

    def main():
        try:
            webhook.fetch()
        except Exception:
            pass
        webhook.fetch()

    in_thread(main)
    assert waited == [0, 5]


@run
async def test_two_deadlines_async():
    """A 429 names two deadlines: 5 s in the headers, 1 s in the body. The later one counts."""
    session = FakeSession(limited(1, quota(0, 5)), OK)
    await fetch(session)
    assert session.sent[1] - session.sent[0] >= 5


def test_two_deadlines_sync(monkeypatch):
    slept, waited = [], []
    fake_time(monkeypatch, slept.append)

    class Session(FakeSyncSession):
        def request(self, *args, **kwargs):
            waited.append(sum(slept))
            return super().request(*args, **kwargs)

    in_thread(sync_webhook(Session(limited(1, quota(0, 5)), OK)).fetch)
    assert waited[1] >= 5


# -- Bad429Body


BAD_429 = {
    'html': HTML_429,
    'no retry_after': (429, HTML_429[1] | JSON, '{}'),
    'null': (429, HTML_429[1] | JSON, '{"retry_after": null}'),
    'a string': (429, HTML_429[1] | JSON, '{"retry_after": "1"}'),
    'not an object': (429, HTML_429[1] | JSON, 'true'),
}


@pytest.mark.parametrize('reply', BAD_429.values(), ids=BAD_429)
def test_bad_429_body_async(reply):
    @run
    async def main():
        with pytest.raises(discord.HTTPException):
            await fetch(FakeSession(reply))

    main()


@pytest.mark.parametrize('reply', BAD_429.values(), ids=BAD_429)
def test_bad_429_body_sync(monkeypatch, reply):
    fake_time(monkeypatch)
    result = in_thread(sync_webhook(FakeSyncSession(reply)).fetch)
    assert isinstance(result, discord.HTTPException), repr(result)


# -- EndlessDelay: a time that is not a finite number


ODD_TIMES = {
    'infinity': '1e999',
    'nan': 'NaN',
    'too large for a float': '1' + '0' * 400,
    'boolean': 'true',
}


def odd_429(value):
    return 429, HTML_429[1] | JSON, '{"retry_after": %s}' % value


@pytest.mark.parametrize('value', ODD_TIMES.values(), ids=ODD_TIMES)
def test_odd_retry_after_async(value):
    """The caller gets an HTTPException, and the next request is not held up."""

    @run
    async def main():
        session = FakeSession(odd_429(value), OK, OK)
        with pytest.raises(discord.HTTPException):
            await asyncio.wait_for(fetch(session), 60)
        await asyncio.wait_for(fetch(session), 60)

    main()


@pytest.mark.parametrize('value', ODD_TIMES.values(), ids=ODD_TIMES)
def test_odd_retry_after_sync(monkeypatch, value):
    fake_time(monkeypatch, real_errors)
    result = in_thread(sync_webhook(FakeSyncSession(odd_429(value), OK)).fetch)
    assert isinstance(result, discord.HTTPException), repr(result)


def real_errors(delay):
    """time.sleep raises an error for infinity and NaN."""
    if not math.isfinite(delay):
        time.sleep(delay)


ODD_HEADERS = {
    'infinity': {'X-Ratelimit-Reset-After': 'inf'},
    'nan': {'X-Ratelimit-Reset-After': 'nan'},
    'text': {'X-Ratelimit-Reset-After': 'soon'},
    'missing': {},
    'infinite reset time': {'X-Ratelimit-Reset': 'inf'},
    'reset time out of range': {'X-Ratelimit-Reset': '1e18'},
}


def odd_quota(headers):
    return {**JSON, 'X-Ratelimit-Remaining': '0', **headers}


@pytest.mark.parametrize('headers', ODD_HEADERS.values(), ids=ODD_HEADERS)
def test_odd_header_async(headers):
    """Discord handled the request. An odd header must not turn that into an error or a hang."""

    @run
    async def main():
        session = FakeSession((200, odd_quota(headers), BODY), OK)
        await asyncio.wait_for(fetch(session), 60)
        await asyncio.wait_for(fetch(session), 60)

    main()


@pytest.mark.parametrize('headers', ODD_HEADERS.values(), ids=ODD_HEADERS)
def test_odd_header_sync(monkeypatch, headers):
    fake_time(monkeypatch, real_errors)
    result = in_thread(sync_webhook(FakeSyncSession((200, odd_quota(headers), BODY))).fetch)
    assert isinstance(result, discord.SyncWebhook), repr(result)


def test_negative_retry_after_sync(monkeypatch):
    """The time has passed already: try again at once. The async code does this today."""
    fake_time(monkeypatch)
    result = in_thread(sync_webhook(FakeSyncSession(limited(-3), OK)).fetch)
    assert isinstance(result, discord.SyncWebhook), repr(result)


# -- OddErrorBody


ODD_BODIES = [
    '5',
    'true',
    '{"message": null}',
    '{"message": 5}',
    '{"message": null, "errors": {"a": "b"}}',
    '{"errors": ["a"]}',
    '{"errors": 5}',
    '{"errors": {"a": {"_errors": [{"message": null}]}}}',
    '{"errors": {"a": {"_errors": ["b", null]}}}',
    '{"errors": {"a": {"_errors": null}}}',
]


@pytest.mark.parametrize('body', ODD_BODIES, ids=lambda body: body[:50])
@pytest.mark.parametrize('status, expected', [(404, discord.NotFound), (429, discord.HTTPException)])
def test_odd_error_body(status, expected, body):
    @run
    async def main():
        with pytest.raises(expected):
            await fetch(FakeSession((status, HTML_429[1] | JSON, body)))

    main()


# -- FalsyResponse


@pytest.mark.parametrize(
    'reply, expected', [((503, JSON, '{}'), discord.DiscordServerError), (limited(1), discord.HTTPException)]
)
def test_falsy_response(monkeypatch, reply, expected):
    fake_time(monkeypatch)
    result = in_thread(sync_webhook(FakeSyncSession(*[reply] * 5)).fetch)
    assert isinstance(result, expected), repr(result)


# -- ResetErrno: a connection reset, where a retry does no harm


class ResettingServer:
    """A real local server. It reads each request completely, and resets the first few connections."""

    def __init__(self, resets):
        self.resets, self.handled = resets, []
        self.socket = socket.create_server(('127.0.0.1', 0))
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                conn, _ = self.socket.accept()
            except OSError:
                return
            # Read the whole request: closing with unread data would cause another reset.
            with conn.makefile('rb') as request:
                method, length = request.readline().split()[0].decode(), 0
                for line in iter(request.readline, b'\r\n'):
                    if line.lower().startswith(b'content-length:'):
                        length = int(line.split(b':')[1])
                self.handled.append((method, request.read(length)))
            if len(self.handled) <= self.resets:
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('HH' if os.name == 'nt' else 'ii', 1, 0))
            else:
                conn.sendall(HTTP_OK)
            conn.close()


HTTP_OK = (
    f'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(BODY)}\r\nConnection: close\r\n\r\n{BODY}'
).encode()


@pytest.fixture
def resetting_server(monkeypatch):
    servers = []

    def start(resets):
        servers.append(ResettingServer(resets))
        monkeypatch.setattr(discord.http.Route, 'BASE', f'http://127.0.0.1:{servers[0].socket.getsockname()[1]}')
        return servers[0]

    yield start
    servers[0].socket.close()


def test_reset_errno_get(resetting_server):
    """Linux reports errno 104, the default Windows loop errno 22. Neither is in the list.

    aiohttp itself sends a GET twice, so the library sees one reset after two connections.
    """
    server = resetting_server(resets=2)

    async def main():
        async with aiohttp.ClientSession() as session:
            await fetch(session, 4)

    asyncio.run(main())
    assert len(server.handled) == 3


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


# -- SelfDeadlock


@pytest.mark.parametrize(
    'is_limited',
    [lambda n: n == 1, lambda n: n % 2 == 1, lambda n: True],
    ids=['first reply is a 429', 'every second reply is a 429', 'every reply is a 429'],
)
def test_self_deadlock_log(monkeypatch, is_limited):
    """A logging handler that sends warnings to the webhook must not hang, or call itself without end."""
    fake_time(monkeypatch)

    class Session(FakeSyncSession):
        def request(self, *args, **kwargs):
            self.sent.append(None)
            return sync_response(*(limited(1) if is_limited(len(self.sent)) else OK))

    session = Session()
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
    # It ends with the data, or with an error after 5 tries, and sends at most 5 warnings of 5 tries each.
    assert isinstance(result, (discord.SyncWebhook, discord.HTTPException)), repr(result)
    assert len(session.sent) <= 30


@pytest.mark.parametrize('nested_reply', [(200, quota(0, 5), BODY), (404, JSON, '{}')], ids=['limited', 'fails'])
def test_self_deadlock_deadline(monkeypatch, nested_reply):
    """What the handler sends waits for the limit too. Whatever it gets, nothing is sent early."""
    now, sent = [0.0], []

    def sleep(delay):
        now[0] += delay

    monkeypatch.setattr(sync_module, 'time', types.SimpleNamespace(sleep=sleep, monotonic=lambda: now[0]))

    class Session(FakeSyncSession):
        def request(self, *args, **kwargs):
            sent.append(now[0])
            return super().request(*args, **kwargs)

    webhook = sync_webhook(Session(limited(5), nested_reply, OK))

    class WebhookHandler(logging.Handler):
        def emit(self, record):
            webhook.fetch()

    def main():
        try:
            webhook.fetch()
        except discord.NotFound:
            webhook.fetch()
        return sent

    handler = WebhookHandler(logging.WARNING)
    logger = logging.getLogger('discord')
    logger.addHandler(handler)
    try:
        result = in_thread(main)
    finally:
        handler.lock = None
        logger.removeHandler(handler)
    assert result == ([0, 5, 10] if nested_reply[0] == 200 else [0, 5, 5])


def test_self_deadlock_hook():
    """Code that runs inside a request, such as a response hook or a signal handler, sends one too."""

    class Session(FakeSyncSession):
        def request(self, *args, **kwargs):
            if not self.sent:
                self.sent.append(None)
                webhook.fetch()
            return super().request(*args, **kwargs)

    webhook = sync_webhook(Session(OK, OK))
    assert isinstance(in_thread(webhook.fetch), discord.SyncWebhook)
