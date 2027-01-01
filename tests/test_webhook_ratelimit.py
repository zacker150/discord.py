"""Tests how webhooks handle rate limits, errors and interruptions. Discord and the clock are the fakes in tests/fakes.

The sections have the names of the bugs in specs/webhook-ratelimit/README.md.
"""

from __future__ import annotations

import asyncio
import functools
import gc
import io
import itertools
import json
import logging
import sys
import threading
import time
import types
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from http.client import RemoteDisconnected
from unittest import mock

import aiohttp
import pytest
import requests
from aiohttp.client_reqrep import ConnectionKey
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError, ProxyError, ReadTimeoutError

import discord
from discord import utils
from discord.webhook import async_ as async_module
from discord.webhook.async_ import AsyncWebhookAdapter, async_context
from fakes.clock import FakeClockLoop, ThreadClock, fake_clock, settle
from fakes.http import Bucket, FakeResponse, FakeSession, FakeSyncSession, Fault, Limits, Rest

TOKEN = 'a' * 68
JSON = {'Content-Type': 'application/json'}
VIA = {**JSON, 'Via': '1.1 google'}  # The library retries a 429 only with this header
BODY = json.dumps({'id': '1', 'type': 1, 'token': TOKEN})
HTML_429 = (429, {'Content-Type': 'text/html', 'Via': '1.1 google'}, '<html>slow down</html>')
# The library remembers the limits of a webhook as long as the process runs. So each test has its own webhook.
webhook_ids = itertools.count(1000)
native_sleep = asyncio.sleep


def quota(remaining, reset_after):
    return {**JSON, 'X-Ratelimit-Remaining': str(remaining), 'X-Ratelimit-Reset-After': str(reset_after)}


def limited(retry_after, headers=JSON):
    return 429, {**VIA, **headers}, json.dumps({'retry_after': retry_after, 'message': 'slow down'})


class WebhookAPI(Rest):
    """Discord with one webhook, which accepts `limit` requests in `seconds`.

    The first requests get the given replies instead: a status, an exception, or status, headers and text. They count too.
    """

    def __init__(self, *replies, limit=1, seconds=None):
        super().__init__(limits=Limits())
        self.webhook_id = next(webhook_ids)
        self.webhook(self.webhook_id, TOKEN)
        if seconds is not None:
            self.limits.bind(Bucket('webhook', limit, seconds, fixed=True), ('*', '/webhooks/.*'))
        for reply in replies:
            if isinstance(reply, tuple):
                reply = (*reply[:2], reply[2].encode())
            self.plans.append(reply if isinstance(reply, Fault) else Fault(reply, after=True))

    @property
    def sent(self):
        return [round(request.at - self.clock_epoch, 3) for request in self.requests]

    @property
    def statuses(self):
        return [request.status for request in self.requests]


@pytest.fixture
def new_api():
    """Makes a WebhookAPI. At the end, each one must have given all its replies, and no other errors."""
    apis = []

    def new(*replies, **options):
        apis.append(WebhookAPI(*replies, **options))
        return apis[-1]

    yield new
    for api in apis:
        api.assert_clean()


def webhook_of(api, webhook_id=None, token=TOKEN):
    return discord.Webhook.partial(webhook_id or api.webhook_id, token, session=FakeSession(api))


def fetch(api):
    # A plain GET on the webhook: the shortest path into AsyncWebhookAdapter.request.
    return webhook_of(api).fetch()


@pytest.fixture
def clock(monkeypatch):
    """The clock of the sync adapter. It starts at 0, and only a sleep moves it forward."""
    clock = ThreadClock()
    monkeypatch.setattr('discord.webhook.sync.time', clock)
    return clock


def sync_webhook(api, clock, webhook_id=None, token=TOKEN):
    session = FakeSyncSession(api, now=clock.monotonic, sleep=clock.sleep)
    return discord.SyncWebhook.partial(webhook_id or api.webhook_id, token, session=session)


def interrupt_once(kind):
    """For ThreadClock.before_sleep: the first sleep is interrupted."""
    interrupts = [kind]

    def before_sleep(delay):
        if interrupts:
            raise interrupts.pop()

    return before_sleep


def during_first_request(webhook, action):
    """Code that runs inside the first request, such as a response hook or a signal handler."""
    send, actions = webhook.session.send, [action]

    def send_and_act(*args, **kwargs):
        response = send(*args, **kwargs)
        if actions:
            actions.pop()()
        return response

    webhook.session.send = send_and_act


def in_thread(func, timeout=30.0):
    """Runs func in a fresh thread. Returns its result or exception, or 'HANG'. The machine may be busy."""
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


# -- LeakedLock


@fake_clock
async def test_timeout_does_not_block_a_waiter(new_api):
    """A call is told that no requests are left, and has a timeout. The next one in line must get its turn."""
    api = new_api(seconds=5)
    first = asyncio.create_task(asyncio.wait_for(fetch(api), 1))
    await asyncio.sleep(0.5)
    second = asyncio.create_task(fetch(api))
    await asyncio.wait([first])
    await second  # Hang
    assert api.sent == [0, 5] and api.statuses == [200, 200]


@fake_clock
async def test_cancelled_call_does_not_block_its_except_block(new_api):
    """Nobody else waits: the exception alone keeps the lock of the cancelled call alive."""
    api = new_api((500, quota(0, 5), BODY), seconds=5)
    task = asyncio.create_task(fetch(api))
    await asyncio.sleep(0.5)
    task.cancel()
    await asyncio.sleep(1)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        await fetch(api)  # Hang
    assert api.statuses == [500, 200]


def test_ctrl_c_does_not_block_the_except_block(new_api, clock):
    """Ctrl-C while the program waits for the limit, then a goodbye message from the except block."""
    clock.before_sleep = interrupt_once(KeyboardInterrupt)
    api = new_api(seconds=5)
    webhook = sync_webhook(api, clock)

    def main():
        try:
            webhook.fetch()
            webhook.fetch()
        except KeyboardInterrupt:
            webhook.fetch()
        return 'said goodbye'

    assert in_thread(main) == 'said goodbye'
    assert api.statuses == [200, 200]


@pytest.mark.parametrize('how', ['cancel', 'error'])
@pytest.mark.parametrize('point', ['enter', 'body', 'exit', 'wait after 429', 'wait after 5xx', 'wait after reset'])
def test_first_call_ends_early(monkeypatch, new_api, point, how):
    """The first call is cancelled, or fails, at each point where it can suspend.

    A second call is cancelled while it waits or runs. A third call must then get through, on time.
    """
    # Until the headers are read, nobody knows about the limit.
    limit_known = point not in ('enter', 'wait after reset')
    replies = {
        'wait after 429': limited(5),
        'wait after 5xx': (503, quota(0, 5), BODY),
        'wait after reset': ConnectionResetError(10054, 'reset'),
    }
    api = new_api(replies.get(point, (200, quota(0, 5), BODY)))

    @fake_clock
    async def main():
        loop = asyncio.get_running_loop()
        reached, forever = asyncio.Event(), asyncio.Event()
        sent, acquired, released = [], [], []

        async def stop_here(*args, **kwargs):
            reached.set()
            if how == 'error':
                raise RuntimeError(point)
            await forever.wait()

        class Session(FakeSession):
            @asynccontextmanager
            async def request(self, *args, **kwargs):
                stop_at = None if sent else point
                sent.append((asyncio.current_task().get_name(), loop.time()))
                async with super().request(*args, **kwargs) as response:
                    if stop_at == 'enter':
                        await stop_here()
                    if stop_at == 'body':
                        response.text = stop_here
                    yield response
                    if stop_at == 'exit':
                        await stop_here()

        async def sleep(delay):
            if point.startswith('wait') and not reached.is_set():
                await stop_here()
            await native_sleep(delay)

        acquire, release = asyncio.Lock.acquire, asyncio.Lock.release

        async def record_acquire(lock):
            await acquire(lock)
            acquired.append(loop.time())

        monkeypatch.setattr(asyncio.Lock, 'acquire', record_acquire)
        monkeypatch.setattr(asyncio, 'sleep', sleep)
        monkeypatch.setattr(asyncio.Lock, 'release', lambda lock: (released.append(loop.time()), release(lock)))
        webhook = discord.Webhook.partial(api.webhook_id, TOKEN, session=Session(api))
        first = asyncio.create_task(webhook.fetch(), name='first')
        await reached.wait()
        second = asyncio.create_task(webhook.fetch(), name='second')
        third = asyncio.create_task(webhook.fetch(), name='third')
        await native_sleep(0)
        if how == 'cancel':
            first.cancel()
        second.cancel()
        results = await asyncio.gather(first, second, third, return_exceptions=True)
        await native_sleep(10)

        assert [type(r) for r in results] == [
            RuntimeError if how == 'error' else asyncio.CancelledError,
            asyncio.CancelledError,
            discord.Webhook,
        ]
        if limit_known:
            assert sent == [('first', 0.0), ('third', 5.0)]
        elif how == 'cancel':
            assert sent == [('first', 0.0), ('third', 0.0)]
        else:
            # The first call was over before the second one started, so the second one could send too.
            assert sent == [('first', 0.0), ('second', 0.0), ('third', 0.0)]
        assert len(released) == len(acquired) >= 2  # each call that got the lock released it once

    main()


# -- ForgottenDelay


@fake_clock
async def test_timeout_does_not_forget_the_limit(new_api):
    """The call that was told to wait gives up. The next one must still wait."""
    api = new_api(limited(5), seconds=5)
    first = asyncio.create_task(asyncio.wait_for(fetch(api), 1))
    await asyncio.sleep(0.5)
    second = asyncio.create_task(fetch(api))
    with pytest.raises(asyncio.TimeoutError):
        await first
    await second
    assert api.sent == [0, 5] and api.statuses == [429, 200]


def test_ctrl_c_does_not_forget_the_limit(new_api, clock):
    """Ctrl-C ends the wait after a 429. The next request must still wait."""
    clock.before_sleep = interrupt_once(KeyboardInterrupt)
    api = new_api(limited(5), seconds=5)
    webhook = sync_webhook(api, clock)

    def main():
        try:
            webhook.fetch()
        except KeyboardInterrupt:
            webhook.fetch()

    in_thread(main)
    assert api.sent == [0, 5] and api.statuses == [429, 200]


# -- LateInterrupt: the first reply says "0 requests left", and the interrupt comes in the 1 s backoff after it


@fake_clock
async def test_cancelled_call_ends_at_once(new_api):
    task = asyncio.create_task(fetch(new_api((500, quota(0, 60), BODY), seconds=60)))
    await asyncio.sleep(0.5)
    task.cancel()
    await asyncio.wait([task])
    assert asyncio.get_running_loop().time() < 1


@pytest.mark.parametrize('kind', [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize('reply', [(500, quota(0, 60), BODY), limited(60)], ids=['5xx', '429'])
def test_interrupted_call_ends_at_once(new_api, clock, reply, kind):
    """Ctrl-C, or sys.exit() in a signal handler."""
    clock.before_sleep = interrupt_once(kind)
    assert isinstance(in_thread(sync_webhook(new_api(reply, seconds=60), clock).fetch), kind)
    assert clock.monotonic() == 0


# -- RetryBeforeReset


@fake_clock
async def test_retry_waits_for_the_reset_async(new_api):
    api = new_api((500, quota(0, 5), BODY), seconds=5)
    await fetch(api)
    assert api.sent == [0, 5] and api.statuses == [500, 200]


def test_retry_waits_for_the_reset_sync(new_api, clock):
    api = new_api((500, quota(0, 5), BODY), seconds=5)
    in_thread(sync_webhook(api, clock).fetch)
    assert api.sent == [0, 5] and api.statuses == [500, 200]


# -- StaleDelay


@fake_clock
async def test_no_wait_for_a_reset_that_has_passed_async(new_api):
    """The limit resets during the 1 s backoff after a 5xx, so nothing is left to wait for."""
    api = new_api((500, quota(0, 0.8), BODY))
    await fetch(api)
    assert api.sent == [0, 1]
    assert asyncio.get_running_loop().time() < 1.1


def test_no_wait_for_a_reset_that_has_passed_sync(new_api, clock):
    in_thread(sync_webhook(new_api((500, quota(0, 0.8), BODY)), clock).fetch)
    assert clock.monotonic() == 1


def test_negative_retry_after_sync(new_api, clock):
    """The time has passed already: try again at once."""
    result = in_thread(sync_webhook(new_api(limited(-3)), clock).fetch)
    assert isinstance(result, discord.SyncWebhook), repr(result)


# -- the stored reset times


@fake_clock
async def test_finished_call_returns_at_once_async(new_api):
    await fetch(new_api(seconds=60))
    deleted = new_api(seconds=60)
    deleted.hooks.clear()
    deleted.expect(404)
    with pytest.raises(discord.NotFound):
        await asyncio.wait_for(fetch(deleted), 1)
    assert asyncio.get_running_loop().time() < 1


def test_finished_call_returns_at_once_sync(new_api, clock):
    assert isinstance(in_thread(sync_webhook(new_api(seconds=60), clock).fetch), discord.SyncWebhook)
    assert clock.monotonic() == 0


def test_no_wait_after_the_last_try(new_api, clock):
    in_thread(sync_webhook(new_api(*[limited(5)] * 5), clock).fetch)
    assert clock.monotonic() == 4 * 5


@fake_clock
async def test_waiters_send_one_per_window(new_api):
    """Three calls start together, and the limit is one request in 5 s. Each one sees what the one before it learned."""
    api = new_api(seconds=5)
    await asyncio.gather(*(fetch(api) for _ in range(3)))
    assert api.sent == [0, 5, 10] and api.statuses == [200] * 3


@fake_clock
async def test_wait_grows_while_waiting(new_api):
    """While a call waits for the reset, another thread learns a later one. The call waits for that one too."""
    api = new_api(seconds=5)
    await fetch(api)
    task = asyncio.create_task(fetch(api))
    await asyncio.sleep(2)
    async_context.get()._resets.delay_by((api.webhook_id, TOKEN), 10, asyncio.get_running_loop().time())
    await task
    assert api.sent == [0, 12]


@fake_clock
async def test_limit_is_for_one_id_and_token_async(new_api):
    api = new_api(seconds=5)
    other_id = api.webhook(next(webhook_ids), TOKEN)['id']
    await fetch(api)
    await webhook_of(api, int(other_id)).fetch()
    api.expect(401)
    with pytest.raises(discord.HTTPException):
        await webhook_of(api, token='wrong').fetch()
    await fetch(api)
    assert api.sent == [0, 0, 0, 5] and api.statuses == [200, 200, 401, 200]


def test_limit_is_for_one_id_and_token_sync(new_api, clock):
    api = new_api(seconds=5)
    other_id = api.webhook(next(webhook_ids), TOKEN)['id']
    api.expect(401)
    webhooks = [sync_webhook(api, clock), sync_webhook(api, clock, int(other_id)), sync_webhook(api, clock, token='wrong')]

    def main():
        for webhook in (*webhooks, webhooks[0]):
            try:
                webhook.fetch()
            except discord.HTTPException as exc:
                assert exc.status == 401

    assert in_thread(main) is None
    assert api.sent == [0, 0, 0, 5] and api.statuses == [200, 200, 401, 200]


@fake_clock
async def test_frozen_clock_async(new_api):
    """Tests of other programs may freeze time.monotonic(). Then a call waits once."""
    api = new_api(limited(5), seconds=5)
    with mock.patch.object(time, 'monotonic', lambda: 1000.0):
        await asyncio.wait_for(fetch(api), 60)
    assert api.sent == [0, 5]


def test_frozen_clock_sync(monkeypatch, new_api, clock):
    slept = []

    def sleep(delay):
        slept.append(delay)
        assert len(slept) < 3

    monkeypatch.setattr('discord.webhook.sync.time', types.SimpleNamespace(monotonic=lambda: 1000.0, sleep=sleep))
    result = in_thread(sync_webhook(new_api(limited(5)), clock).fetch)
    assert isinstance(result, discord.SyncWebhook), repr(result)
    assert slept == [5]


def test_wait_longer_than_time_sleep_allows(new_api, clock):
    """time.sleep raises OverflowError beyond threading.TIMEOUT_MAX."""
    slept = []
    clock.before_sleep = slept.append
    in_thread(sync_webhook(new_api(limited(1e11)), clock).fetch)
    assert clock.monotonic() == pytest.approx(1e11)
    assert max(slept) <= threading.TIMEOUT_MAX


def test_threads_keep_the_latest_time():
    """A second thread stores a later time while the first one is between reading and writing."""
    resets = async_module._ResetTimes()
    threads = []

    class Times(dict):
        def get(self, *args):
            value = super().get(*args)
            if not threads:
                threads.append(threading.Thread(target=resets.delay_by, args=('bucket', 60, 0.0)))
                threads[0].start()
                threads[0].join(0.5)
            return value

    resets._times = Times()
    resets.delay_by('bucket', 5, 0.0)
    threads[0].join()
    assert resets.remaining('bucket', 0.0) == 60


def test_past_times_are_dropped():
    resets = async_module._ResetTimes()
    for n in range(1000):
        resets.delay_by(n, 5, now=n)
    assert set(resets._times) == set(range(995, 1000))


def test_an_earlier_time_does_not_replace_a_later_one():
    """The replies of two threads can arrive in any order."""
    resets = async_module._ResetTimes()
    resets.delay_by('bucket', 10, now=0.0)
    resets.delay_by('bucket', 5, now=1.0)
    assert resets.remaining('bucket', 1.0) == 9


def test_hook_may_wait_for_another_thread(new_api, clock):
    """Threads share the limits, but not the lock. So code inside a request can wait for a thread that sends too."""
    api = new_api()
    webhook = sync_webhook(api, clock)

    def send_and_wait():
        worker = threading.Thread(target=webhook.fetch, daemon=True)
        worker.start()
        worker.join()

    during_first_request(webhook, send_and_wait)
    assert isinstance(in_thread(webhook.fetch), discord.SyncWebhook)
    assert api.statuses == [200, 200]


# -- CrossLoopLock: threads, each with its own event loop and session, and one webhook


@pytest.mark.parametrize('loops', [2, 3])
def test_event_loops_share_a_webhook(new_api, loops):
    """The first loop gets its reply when each of the others has its own one, or waits for the first."""
    api = new_api()
    results = ['HANG'] * loops
    stopped = [threading.Event() for _ in range(loops)]
    replies = []

    async def main(n):
        if n == 0:
            gate = asyncio.Event()
            api.plans.append(Fault(gate=gate))
            replies.append(functools.partial(asyncio.get_running_loop().call_soon_threadsafe, gate.set))
        call = asyncio.ensure_future(fetch(api))
        await settle()
        stopped[n].set()
        return await call

    def loop_thread(n):
        try:
            results[n] = asyncio.run(main(n))
        except Exception as exc:
            results[n] = exc

    threads = [threading.Thread(target=loop_thread, args=(n,), daemon=True) for n in range(loops)]
    for thread, event in zip(threads, stopped):
        thread.start()
        assert event.wait(30)
    replies[0]()
    for thread in threads:
        thread.join(10)
    assert [type(result) for result in results] == [discord.Webhook] * loops, results


@pytest.mark.parametrize('close', [True, False])
def test_abandoned_loop_is_freed(new_api, close):
    """The adapter lives as long as the process. It must not keep a loop alive, not even an unclosed one."""
    api = new_api(limit=3, seconds=60)
    loop = FakeClockLoop()
    ref = weakref.ref(loop)

    # Two calls: the second one has to wait, which ties the lock to the loop. The third one uses up the limit.
    async def main():
        await asyncio.gather(fetch(api), fetch(api))
        await fetch(api)

    loop.run_until_complete(main())
    if close:
        loop.close()
    del loop
    gc.collect()
    assert ref() is None


def test_loops_in_many_threads(new_api):
    """Threads add loops to the shared dictionary, and drop them, all at the same time."""
    adapter, loops = AsyncWebhookAdapter(), []
    api = new_api(limit=4, seconds=3600)
    api.limits.global_limit = 800  # This is about threads, not about the limit of 50 requests per second for all webhooks
    webhooks = [int(api.webhook(next(webhook_ids), TOKEN)['id']) for _ in range(200)]

    async def main(webhook_id):
        async_context.set(adapter)
        webhook = webhook_of(api, webhook_id)
        await asyncio.gather(*(webhook.fetch() for _ in range(3)))
        await webhook.fetch()

    def worker(n):
        for i in range(25):
            # A real loop connects two sockets. On Windows that can wait forever if the machine has too many connections.
            loop = FakeClockLoop()
            loops.append(weakref.ref(loop))
            loop.run_until_complete(main(webhooks[25 * n + i]))
            if i % 2:
                loop.close()
            del loop
            if i % 5 == n % 5:
                gc.collect()

    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(worker, range(8)))
    finally:
        sys.setswitchinterval(interval)
    gc.collect()
    assert len(loops) == 200 and not any(ref() for ref in loops)
    assert not len(adapter._locks)
    assert len(adapter._resets._times) == 200
    assert api.statuses == [200] * 800


# -- SelfDeadlock


class WebhookLogHandler(logging.Handler):
    """Sends the warnings of the library to a webhook, while the block runs."""

    def __init__(self, webhook):
        super().__init__(logging.WARNING)
        self.webhook = webhook

    def emit(self, record):
        self.webhook.fetch()

    def __enter__(self):
        logging.getLogger('discord').addHandler(self)

    def __exit__(self, *args):
        self.lock = None  # a hung thread holds it, and logging.shutdown would wait for it
        logging.getLogger('discord').removeHandler(self)


@pytest.mark.parametrize(
    'is_limited',
    [lambda n: n == 1, lambda n: n % 2 == 1, lambda n: True],
    ids=['first reply is a 429', 'every second reply is a 429', 'every reply is a 429'],
)
def test_log_handler_sends_to_the_limited_webhook(new_api, clock, is_limited):
    """The handler must not hang, or call itself without end."""

    class Replies:
        def handle(self, *args, **kwargs):
            if is_limited(len(api.requests)):
                return 429, {'Via': '1.1 google'}, {'retry_after': 1, 'message': 'slow down'}
            return 200, {}, api.hooks[str(api.webhook_id)]

    api = new_api()
    api.mount(Replies(), ('GET', '/webhooks/.*'))
    webhook = sync_webhook(api, clock)
    with WebhookLogHandler(webhook):
        result = in_thread(webhook.fetch)
    # It ends with the data, or with an error after 5 tries, and sends at most 5 warnings of 5 tries each.
    assert isinstance(result, (discord.SyncWebhook, discord.HTTPException)), repr(result)
    assert len(api.requests) <= 30


def test_log_handler_waits_for_the_limit(new_api, clock):
    """What the handler sends waits too, and uses up the next request."""
    api = new_api(limited(5), seconds=5)
    webhook = sync_webhook(api, clock)
    with WebhookLogHandler(webhook):
        in_thread(webhook.fetch)
    assert api.sent == [0, 5, 10] and api.statuses == [429, 200, 200]


def test_log_handler_fails_after_the_limit(new_api, clock):
    """What the handler sends gets an error, which ends the call too. The next one is not sent early."""
    api = new_api(limited(5), (404, JSON, '{}'))
    webhook = sync_webhook(api, clock)

    def main():
        try:
            webhook.fetch()
        except discord.NotFound:
            webhook.fetch()

    with WebhookLogHandler(webhook):
        in_thread(main)
    assert api.sent == [0, 5, 5] and api.statuses == [429, 404, 200]


def test_request_from_inside_a_request(new_api, clock):
    """Code that runs inside a request, such as a response hook or a signal handler, sends one too."""
    api = new_api()
    webhook = sync_webhook(api, clock)
    during_first_request(webhook, webhook.fetch)
    assert isinstance(in_thread(webhook.fetch), discord.SyncWebhook)
    assert api.statuses == [200, 200]


# -- FalsyResponse


@pytest.mark.parametrize('reply, expected', [(503, discord.DiscordServerError), (limited(1), discord.HTTPException)])
def test_error_after_the_last_try(new_api, clock, reply, expected):
    result = in_thread(sync_webhook(new_api(*[reply] * 5), clock).fetch)
    assert type(result) is expected, repr(result)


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


@pytest.mark.parametrize('body', ODD_BODIES)
@fake_clock
async def test_odd_error_body(new_api, body):
    with pytest.raises(discord.NotFound):
        await fetch(new_api((404, JSON, body)))


def test_deeply_nested_error_body():
    """Deeper than the recursion limit. The JSON parser of new Python versions accepts this."""
    nested = 1
    for _ in range(5000):
        nested = {'a': nested}
    error = discord.HTTPException(FakeResponse(400, {}, b''), {'message': 'no', 'errors': nested})
    assert error.text == 'no'
    assert discord.HTTPException(FakeResponse(400, {}, b''), ['a']).text == "['a']"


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
    error = discord.HTTPException(FakeResponse(400, {}, b''), body)
    code = body.get('code', 0) if isinstance(body, dict) else 0
    assert (error.text, error.code) == (text, code)
    assert str(error) == f'400 Bad Request (error code: {code})' + (f': {text}' if text else '')


# -- Bad429Body


BAD_429 = [
    HTML_429,
    *((429, VIA, body) for body in ('{"retry_after": null}', '{"retry_after": "1"}', '{}', *ODD_BODIES)),
]


@pytest.mark.parametrize('reply', BAD_429, ids=lambda reply: reply[2])
@fake_clock
async def test_429_without_a_time_async(new_api, reply):
    with pytest.raises(discord.HTTPException):
        await fetch(new_api(reply))


@pytest.mark.parametrize('reply', BAD_429, ids=lambda reply: reply[2])
def test_429_without_a_time_sync(new_api, clock, reply):
    result = in_thread(sync_webhook(new_api(reply), clock).fetch)
    assert isinstance(result, discord.HTTPException), repr(result)


# -- EndlessDelay: a time that is not a finite number


ODD_TIMES = {
    'infinity': '1e999',
    'nan': 'NaN',
    'too large for a float': '1' + '0' * 400,
    'boolean': 'true',
}


def odd_429(value):
    return 429, VIA, '{"retry_after": %s}' % value


def no_endless_sleep(delay):
    assert delay < 1e6


@pytest.mark.parametrize('value', ODD_TIMES.values(), ids=ODD_TIMES)
@pytest.mark.parametrize('decoder', ['json', 'orjson'])
@fake_clock
async def test_odd_retry_after_async(monkeypatch, new_api, value, decoder):
    """The caller gets an error, and the next request is not held up.

    orjson, from the `speed` extra, refuses a body with a number that is not finite.
    """
    monkeypatch.setattr(utils, '_from_json', pytest.importorskip(decoder).loads)
    refused = decoder == 'orjson' and value != 'true'
    api = new_api(odd_429(value))
    with pytest.raises(json.JSONDecodeError if refused else discord.HTTPException):
        await asyncio.wait_for(fetch(api), 60)
    await asyncio.wait_for(fetch(api), 60)


@pytest.mark.parametrize('value', ODD_TIMES.values(), ids=ODD_TIMES)
def test_odd_retry_after_sync(new_api, clock, value):
    clock.before_sleep = no_endless_sleep
    webhook = sync_webhook(new_api(odd_429(value)), clock)
    result = in_thread(webhook.fetch)
    assert isinstance(result, discord.HTTPException), repr(result)
    assert isinstance(in_thread(webhook.fetch), discord.SyncWebhook)


ODD_HEADERS = {
    'infinity': {'X-Ratelimit-Reset-After': 'inf'},
    'nan': {'X-Ratelimit-Reset-After': 'nan'},
    'text': {'X-Ratelimit-Reset-After': 'soon'},
    'missing': {},
    'infinite reset time': {'X-Ratelimit-Reset': 'inf'},
    'reset time out of range': {'X-Ratelimit-Reset': '1e18'},
}


@pytest.mark.parametrize('headers', ODD_HEADERS.values(), ids=ODD_HEADERS)
@fake_clock
async def test_odd_header_async(new_api, headers):
    """Discord handled the request. An odd header must not turn that into an error or a hang."""
    api = new_api((200, {**JSON, 'X-Ratelimit-Remaining': '0', **headers}, BODY))
    await asyncio.wait_for(fetch(api), 60)
    await asyncio.wait_for(fetch(api), 60)


@pytest.mark.parametrize('headers', ODD_HEADERS.values(), ids=ODD_HEADERS)
def test_odd_header_sync(new_api, clock, headers):
    clock.before_sleep = no_endless_sleep
    webhook = sync_webhook(new_api((200, {**JSON, 'X-Ratelimit-Remaining': '0', **headers}, BODY)), clock)
    for _ in range(2):
        result = in_thread(webhook.fetch)
        assert isinstance(result, discord.SyncWebhook), repr(result)


# -- LimitHeaderLost


@pytest.mark.parametrize('status', [200, 429])
@fake_clock
async def test_timeout_after_the_headers(new_api, status):
    """The headers say that no requests are left. A timeout while the body arrives must not lose that."""
    _, headers, body = limited(5, quota(0, 5))
    reply = None if status == 200 else (429, headers, body.encode())
    api = new_api(Fault(reply, after=True, body_delay=60), seconds=5)
    first = asyncio.create_task(asyncio.wait_for(fetch(api), 1))
    await asyncio.sleep(0.5)
    second = asyncio.create_task(fetch(api))
    with pytest.raises(asyncio.TimeoutError):
        await first
    await second
    assert api.sent == [0, 5] and api.statuses == [status, 200]


def break_first_body(webhook):
    """The connection breaks while the first body arrives. requests reads the body inside send(), except with stream=True."""
    send = webhook.session.send

    def send_and_break(request, **kwargs):
        webhook.session.send = send
        response = send(request, **kwargs)
        response._content = response._content_consumed = False
        response.raw = mock.Mock(**{'stream.side_effect': ProtocolError('broken')})
        if not kwargs['stream']:
            response.content
        return response

    webhook.session.send = send_and_break


@pytest.mark.parametrize('status', [200, 429])
def test_broken_body_after_the_headers(new_api, clock, status):
    api = new_api(limited(1, quota(0, 5)) if status == 429 else None, seconds=5)
    webhook = sync_webhook(api, clock)
    break_first_body(webhook)
    result = in_thread(webhook.fetch)
    assert isinstance(result, discord.SyncWebhook), repr(result)
    assert api.sent == [0, 5] and api.statuses == [status, 200]


@pytest.mark.parametrize('body, seconds', [(HTML_429[2], 5), ('{"retry_after": 1}', 1)], ids=['html', 'json'])
def test_429_that_is_not_retried(new_api, clock, body, seconds):
    """It has no Via header. Its headers say that no requests are left for 5 s, so the next request must wait.

    A retry_after in the body is the better time.
    """
    api = new_api((429, {**JSON, **quota(0, 5)} if seconds == 1 else {**quota(0, 5), 'Content-Type': 'text/html'}, body))
    webhook = sync_webhook(api, clock)

    def main():
        try:
            webhook.fetch()
        except discord.HTTPException:
            webhook.fetch()

    in_thread(main)
    assert api.sent == [0, seconds] and api.statuses == [429, 200]


@fake_clock
async def test_time_in_the_body_of_a_429_async(new_api):
    """The body says when the next request is free: in 1 s. The headers say when all of them are: in 5 s.

    Nobody sends earlier than in 1 s, or waits longer.
    """
    api = new_api(limited(1, quota(0, 5)))
    await asyncio.gather(fetch(api), fetch(api))
    assert api.sent == [0, 1, 1] and api.statuses == [429, 200, 200]


def test_time_in_the_body_of_a_429_sync(new_api, clock):
    api = new_api(limited(1, quota(0, 5)))
    in_thread(sync_webhook(api, clock).fetch)
    assert api.sent == [0, 1] and api.statuses == [429, 200]


@pytest.mark.parametrize('headers', ODD_HEADERS.values(), ids=ODD_HEADERS)
def test_429_with_an_odd_header_is_retried(new_api, clock, headers):
    """The body has a usable time, so an odd header must not become an error."""
    reply = limited(1, {**JSON, 'X-Ratelimit-Remaining': '0', **headers})
    api = new_api(reply)

    @fake_clock
    async def main():
        await asyncio.wait_for(fetch(api), 60)

    main()
    clock.before_sleep = no_endless_sleep
    sync_api = new_api(reply)
    assert isinstance(in_thread(sync_webhook(sync_api, clock).fetch), discord.SyncWebhook)
    assert api.sent == sync_api.sent == [0, 1]


# -- ResetErrno


def connection_reset(number):
    """What aiohttp raises. The number is 104 on Linux, 54 on macOS, and 22 or 10054 on Windows."""
    error = aiohttp.ClientOSError(number, 'Connection reset by peer')
    error.__cause__ = ConnectionResetError(number, 'Connection reset by peer')
    return error


@pytest.mark.parametrize('number', [22, 54, 104, 10054])
@fake_clock
async def test_get_is_repeated_after_a_reset(new_api, number):
    api = new_api(*[connection_reset(number) for _ in range(4)])
    await fetch(api)
    assert api.sent == [0, 1, 4, 9, 16]
    with pytest.raises(aiohttp.ClientOSError):
        await fetch(new_api(*[connection_reset(number) for _ in range(5)]))


@fake_clock
async def test_failed_connect_of_a_post_is_not_repeated(new_api):
    """The POST may have been handled: the server can answer with a redirect, and the new address can't be reached."""
    key = ConnectionKey('discord.com', 443, True, True, None, None, None)
    error = aiohttp.ClientConnectorError(key, ConnectionResetError(104, 'Connection reset by peer'))
    error.__cause__ = ConnectionResetError(104, 'Connection reset by peer')
    api = new_api(error)
    with pytest.raises(aiohttp.ClientConnectorError):
        await webhook_of(api).send('hi')
    assert [message['content'] for message in api.messages.values()] == ['hi']


@fake_clock
async def test_unrelated_error_is_not_repeated(new_api):
    """An error that is only raised near a reset is not a reset, and a cause may be the error itself."""
    unrelated = FileNotFoundError(2, 'certificate file unavailable')
    unrelated.__context__ = ConnectionResetError(104, 'Connection reset by peer')
    circular = aiohttp.ClientOSError(1, 'unreachable')
    circular.__cause__ = circular
    for error in (unrelated, circular):
        api = new_api(error)
        with pytest.raises(type(error)):
            await fetch(api)
        assert len(api.requests) == 1


# -- Lost replies. See "A lost reply" in the README


CALLS = {
    'fetch': lambda webhook, message: webhook.fetch(),
    'edit': lambda webhook, message: webhook.edit(name='new'),
    'fetch_message': lambda webhook, message: webhook.fetch_message(message.id),
    'edit_message': lambda webhook, message: webhook.edit_message(message.id, content='new'),
    'delete_message': lambda webhook, message: webhook.delete_message(message.id),
    'delete': lambda webhook, message: webhook.delete(),
}
both = pytest.mark.parametrize('kind', ['async', 'sync'])


def lost(how, after=True):
    """The connection is closed ('drop'), is reset, or ends in the middle of the reply ('cut', always handled).

    104 is the number of Linux. After those of macOS and Windows, a Webhook repeats everything.
    """
    return Fault(how, after=after, errno=104)


def play(kind, api, clock, call, *faults):
    """Posts a message, then makes one call whose requests have these faults. Returns what it returns or raises."""

    def sync_main():
        webhook = sync_webhook(api, clock)
        message = webhook.send('old', wait=True)
        api.plans.extend(faults)
        return call(webhook, message)

    async def main():
        webhook = webhook_of(api)
        message = await webhook.send('old', wait=True)
        api.plans.extend(faults)
        return await call(webhook, message)

    try:
        return sync_main() if kind == 'sync' else fake_clock(main)()
    except Exception as exc:
        return exc


@both
@pytest.mark.parametrize('call', CALLS)
@pytest.mark.parametrize('how', ['drop', 'reset'])
def test_lost_requests_are_sent_again(new_api, clock, kind, call, how):
    """Discord gets the fifth one. If that one is lost too, the caller gets the error."""
    api = new_api()
    result = play(kind, api, clock, CALLS[call], *[lost(how, after=False)] * 4)
    assert not isinstance(result, Exception)
    assert api.sent[1:] == [0, 1, 4, 9, 16]
    api = new_api()
    result = play(kind, api, clock, CALLS[call], *[lost(how, after=False)] * 5)
    assert isinstance(result, (OSError, aiohttp.ServerDisconnectedError))
    assert len(api.requests) == 6


@both
@pytest.mark.parametrize('call', CALLS)
@pytest.mark.parametrize('how', ['drop', 'reset', 'cut'])
def test_handled_requests_are_sent_again(new_api, clock, kind, call, how):
    """Discord handles the first one. An edit that comes twice changes nothing more, and a deletion finds nothing."""
    api = new_api()
    result = play(kind, api, clock, CALLS[call], lost(how))
    if 'delete' in call and how != 'cut':  # the reply to a deletion has no body
        assert isinstance(result, discord.NotFound)
        api.violations.clear()
    else:
        assert not isinstance(result, Exception)
    assert len(api.requests) == 2 + (how != 'cut' or 'delete' not in call)
    assert [message['content'] for message in api.messages.values()] == (
        [] if call == 'delete_message' else ['new' if call == 'edit_message' else 'old']
    )


@both
@pytest.mark.parametrize('how', ['drop', 'reset', 'cut'])
def test_lost_message_is_not_sent_again(new_api, clock, kind, how):
    """Discord would post it twice: a webhook's message has no nonce."""
    api = new_api()
    result = play(kind, api, clock, lambda webhook, _: webhook.send('new', wait=True), lost(how))
    assert isinstance(result, (OSError, aiohttp.ServerDisconnectedError, aiohttp.ClientPayloadError))
    assert [message['content'] for message in api.messages.values()] == ['old', 'new']


@both
def test_file_of_an_edit_is_sent_again(new_api, clock, kind):
    api = new_api()
    file = discord.File(io.BytesIO(b'content'), 'a.txt')
    play(kind, api, clock, lambda webhook, message: webhook.edit_message(message.id, attachments=[file]), lost('drop'))
    (message,) = api.messages.values()
    assert [attachment['size'] for attachment in message['attachments']] == [len(b'content')]
    assert [list(request.files.values()) for request in api.requests[1:]] == [[('a.txt', b'content')]] * 2


@both
def test_next_try_waits_for_the_limit(new_api, clock, kind):
    """The headers of the lost reply said that no requests are left."""
    api = new_api(limit=2, seconds=30)
    play(kind, api, clock, CALLS['edit_message'], lost('cut'))
    assert api.sent == [0, 0, 30] and api.statuses == [200] * 3


SYNC_ERRORS = {
    'silence': lambda: requests.ReadTimeout(ReadTimeoutError(mock.Mock(), '/', 'Read timed out.')),
    'silence in the body': lambda: requests.ConnectionError(ReadTimeoutError(mock.Mock(), '/', 'Read timed out.')),
    'no connection': lambda: requests.ConnectionError(MaxRetryError(mock.Mock(), '/', OSError('refused'))),
    'no details': lambda: requests.ConnectionError(),
    'no connection to the proxy': lambda: behind_proxy(NewConnectionError(mock.Mock(), 'refused')),
    'proxy refuses the connection': lambda: behind_proxy(
        OSError('Tunnel connection failed: 407 Proxy Authentication Required')
    ),
    'proxy is silent': lambda: behind_proxy(TimeoutError('timed out')),
}


def behind_proxy(error):
    """urllib3 blames the proxy for every error of a connection that it has closed again."""
    return requests.exceptions.ProxyError(MaxRetryError(mock.Mock(), '/', ProxyError('Unable to connect to proxy', error)))


@pytest.mark.parametrize('error', SYNC_ERRORS)
def test_other_errors_are_not_repeated(new_api, clock, error):
    api = new_api()
    error = SYNC_ERRORS[error]()
    assert play('sync', api, clock, CALLS['edit_message'], Fault(error)) is error
    assert len(api.requests) == 2


@pytest.mark.parametrize(
    'error',
    [
        RemoteDisconnected('closed'),
        ConnectionResetError(104, 'reset'),
        ConnectionAbortedError(10053, 'aborted'),
        BrokenPipeError(32, 'broken pipe'),
    ],
    ids=repr,
)
def test_lost_connection_through_a_proxy_is_repeated(new_api, clock, error):
    api = new_api()
    play('sync', api, clock, CALLS['edit_message'], Fault(behind_proxy(error), after=True))
    assert [message['content'] for message in api.messages.values()] == ['new'] and len(api.requests) == 3


@fake_clock
async def test_lost_connection_of_an_edit_is_repeated(new_api):
    """aiohttp puts the error of the system into different places."""
    broken = aiohttp.ClientOSError(None, 'Can not write request body')
    broken.__cause__ = BrokenPipeError(32, 'Broken pipe')
    for error in (broken, ConnectionAbortedError(10053, 'aborted'), connection_reset(22)):
        api = new_api(error)
        await webhook_of(api).edit(name='new')
        assert len(api.requests) == 2
