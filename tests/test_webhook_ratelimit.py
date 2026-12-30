"""Tests how webhooks handle rate limits, errors and interruptions. Only the network and the clock are fake.

The sections have the names of the bugs in specs/webhook-ratelimit/README.md.
"""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import sys
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor

import aiohttp
import pytest
from aiohttp.client_reqrep import ConnectionKey

import discord
from discord import utils
from discord.webhook import async_ as async_module
from discord.webhook.async_ import AsyncWebhookAdapter, async_context
from fake_webhooks import (
    BODY,
    HTML_429,
    JSON,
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
    run,
    sync_response,
    sync_webhook,
    webhook_ids,
)

native_sleep = asyncio.sleep


# -- LeakedLock


@run
async def test_timeout_does_not_block_a_waiter():
    """A call is told that no requests are left, and has a timeout. The next one in line must get its turn."""
    session = FakeSession((200, quota(0, 5), BODY), OK)
    first = asyncio.create_task(asyncio.wait_for(fetch(session), 1))
    await asyncio.sleep(0.5)
    second = asyncio.create_task(fetch(session))
    await asyncio.wait([first])
    await second  # Hang


@run
async def test_cancelled_call_does_not_block_its_except_block():
    """Nobody else waits: the exception alone keeps the lock of the cancelled call alive."""
    session = FakeSession((500, quota(0, 5), BODY), OK)
    task = asyncio.create_task(fetch(session))
    await asyncio.sleep(0.5)
    task.cancel()
    await asyncio.sleep(1)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        await fetch(session)  # Hang


def test_ctrl_c_does_not_block_the_except_block(monkeypatch):
    """Ctrl-C while the program waits for the limit, then a goodbye message from the except block."""
    fake_time(monkeypatch, interrupt_once(KeyboardInterrupt))
    webhook = sync_webhook(FakeSyncSession((200, quota(0, 5), BODY), OK))

    def main():
        try:
            webhook.fetch()
            webhook.fetch()
        except KeyboardInterrupt:
            webhook.fetch()
        return 'said goodbye'

    assert in_thread(main) == 'said goodbye'


@pytest.mark.parametrize('how', ['cancel', 'error'])
@pytest.mark.parametrize('point', ['enter', 'body', 'exit', 'wait after 429', 'wait after 5xx', 'wait after reset'])
def test_first_call_ends_early(monkeypatch, point, how):
    """The first call is cancelled, or fails, at each point where it can suspend.

    A second call is cancelled while it waits or runs. A third call must then get through, on time.
    """
    # Until the headers are read, nobody knows about the limit.
    limit_known = point not in ('enter', 'wait after reset')

    @run
    async def main():
        loop = asyncio.get_running_loop()
        reached, forever = asyncio.Event(), asyncio.Event()
        sent, acquired, released = [], [], []

        async def stop_here():
            reached.set()
            if how == 'error':
                raise RuntimeError(point)
            await forever.wait()

        class Response(FakeResponse):
            async def __aenter__(self):
                if point == 'enter':
                    await stop_here()
                return self

            async def text(self, encoding=None):
                if point == 'body':
                    await stop_here()
                return self.body

            async def __aexit__(self, *args):
                if point == 'exit':
                    await stop_here()

        class Session(FakeSession):
            def request(self, *args, **kwargs):
                sent.append((asyncio.current_task().get_name(), loop.time()))
                if len(sent) > 1:
                    return FakeResponse(*OK)
                if point == 'wait after reset':
                    raise ConnectionResetError(10054, 'reset')
                if point == 'wait after 429':
                    return Response(*limited(5))
                return Response(503 if point == 'wait after 5xx' else 200, quota(0, 5), BODY)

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
        session = Session()
        first = asyncio.create_task(fetch(session), name='first')
        await reached.wait()
        second = asyncio.create_task(fetch(session), name='second')
        third = asyncio.create_task(fetch(session), name='third')
        await native_sleep(0)
        if how == 'cancel':
            first.cancel()
        second.cancel()
        results = await asyncio.gather(first, second, third, return_exceptions=True)
        await native_sleep(10)

        assert [type(r) for r in results] == [
            RuntimeError if how == 'error' else asyncio.CancelledError,
            asyncio.CancelledError,
            dict,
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


@run
async def test_timeout_does_not_forget_the_limit():
    """The call that was told to wait gives up. The next one must still wait."""
    session = FakeSession(limited(5), OK)
    first = asyncio.create_task(asyncio.wait_for(fetch(session), 1))
    await asyncio.sleep(0.5)
    second = asyncio.create_task(fetch(session))
    await asyncio.wait([first])
    await second
    assert session.sent[1] - session.sent[0] >= 5


def test_ctrl_c_does_not_forget_the_limit(monkeypatch):
    """Ctrl-C ends the wait after a 429. The next request must still wait."""
    fake_time(monkeypatch, interrupt_once(KeyboardInterrupt))
    session = FakeSyncSession(limited(5), OK)
    webhook = sync_webhook(session)

    def main():
        try:
            webhook.fetch()
        except KeyboardInterrupt:
            webhook.fetch()

    in_thread(main)
    assert session.sent == [0, 5]


# -- LateInterrupt: the first reply says "0 requests left", and the interrupt comes in the 1 s backoff after it


@run
async def test_cancelled_call_ends_at_once():
    task = asyncio.create_task(fetch(FakeSession((500, quota(0, 60), BODY), OK)))
    await asyncio.sleep(0.5)
    task.cancel()
    await asyncio.wait([task])
    assert asyncio.get_running_loop().time() < 1


@pytest.mark.parametrize('kind', [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize('reply', [(500, quota(0, 60), BODY), limited(60)], ids=['5xx', '429'])
def test_interrupted_call_ends_at_once(monkeypatch, reply, kind):
    """Ctrl-C, or sys.exit() in a signal handler."""
    now = fake_time(monkeypatch, interrupt_once(kind))
    assert isinstance(in_thread(sync_webhook(FakeSyncSession(reply, OK)).fetch), kind)
    assert now[0] == 0


# -- RetryBeforeReset


@run
async def test_retry_waits_for_the_reset_async():
    session = FakeSession((500, quota(0, 5), BODY), OK)
    await fetch(session)
    assert session.sent[1] - session.sent[0] >= 5


def test_retry_waits_for_the_reset_sync(monkeypatch):
    fake_time(monkeypatch)
    session = FakeSyncSession((500, quota(0, 5), BODY), OK)
    in_thread(sync_webhook(session).fetch)
    assert session.sent == [0, 5]


# -- StaleDelay


@run
async def test_no_wait_for_a_reset_that_has_passed_async():
    """The limit resets during the 1 s backoff after a 5xx, so nothing is left to wait for."""
    session = FakeSession((500, quota(0, 0.8), BODY), OK)
    await fetch(session)
    assert asyncio.get_running_loop().time() - session.sent[1] < 0.1


def test_no_wait_for_a_reset_that_has_passed_sync(monkeypatch):
    now = fake_time(monkeypatch)
    in_thread(sync_webhook(FakeSyncSession((500, quota(0, 0.8), BODY), OK)).fetch)
    assert now[0] == 1


def test_negative_retry_after_sync(monkeypatch):
    """The time has passed already: try again at once."""
    fake_time(monkeypatch)
    result = in_thread(sync_webhook(FakeSyncSession(limited(-3), OK)).fetch)
    assert isinstance(result, discord.SyncWebhook), repr(result)


# -- the stored reset times


@run
async def test_finished_call_returns_at_once_async():
    await fetch(FakeSession((200, quota(0, 60), BODY)))
    with pytest.raises(discord.HTTPException):
        await asyncio.wait_for(fetch(FakeSession((404, quota(0, 60), '{}')), 2), 1)
    assert asyncio.get_running_loop().time() < 1


def test_finished_call_returns_at_once_sync(monkeypatch):
    now = fake_time(monkeypatch)
    assert isinstance(in_thread(sync_webhook(FakeSyncSession((200, quota(0, 60), BODY))).fetch), discord.SyncWebhook)
    assert now[0] == 0


def test_no_wait_after_the_last_try(monkeypatch):
    now = fake_time(monkeypatch)
    in_thread(sync_webhook(FakeSyncSession(*[limited(5)] * 5)).fetch)
    assert now[0] == 4 * 5


@run
async def test_waiters_send_one_per_window():
    """Three calls start together, and every reply says "0 left, 5 s". Each one sees what the one before it learned."""
    session = FakeSession(*[(200, quota(0, 5), BODY)] * 3)
    await asyncio.gather(*(fetch(session) for _ in range(3)))
    assert [round(t) for t in session.sent] == [0, 5, 10]


@run
async def test_wait_grows_while_waiting():
    """While a call waits for the reset, another thread learns a later one. The call waits for that one too."""
    session = FakeSession((200, quota(0, 5), BODY), OK)
    await fetch(session)
    task = asyncio.create_task(fetch(session))
    await asyncio.sleep(2)
    async_context.get()._resets.delay_by((1, TOKEN), 10, asyncio.get_running_loop().time())
    await task
    assert session.sent[1] >= 12


@run
async def test_limit_is_for_one_id_and_token_async():
    session = FakeSession((200, quota(0, 5), BODY), OK, OK, OK)
    for webhook_id, token in ((1, TOKEN), (2, TOKEN), (1, 'other'), (1, TOKEN)):
        await fetch(session, webhook_id, token)
    assert [round(t) for t in session.sent] == [0, 0, 0, 5]


def test_limit_is_for_one_id_and_token_sync(monkeypatch):
    fake_time(monkeypatch)
    session = FakeSyncSession((200, quota(0, 5), BODY), OK, OK, OK)
    webhook = sync_webhook(session)
    others = sync_webhook(session), sync_webhook(session, webhook.id, 'other')
    in_thread(lambda: [w.fetch() for w in (webhook, *others, webhook)])
    assert session.sent == [0, 0, 0, 5]


@run
async def test_frozen_clock_async():
    """Tests of other programs may freeze time.monotonic(). Then a call waits once."""
    async_module.time.monotonic = lambda: 1000.0
    session = FakeSession(limited(5), OK)
    await asyncio.wait_for(fetch(session), 60)
    assert [round(t) for t in session.sent] == [0, 5]


def test_frozen_clock_sync(monkeypatch):
    slept = []

    def sleep(delay):
        slept.append(delay)
        now[0] -= delay  # undoes the step that fake_time makes
        assert len(slept) < 3

    now = fake_time(monkeypatch, sleep)
    result = in_thread(sync_webhook(FakeSyncSession(limited(5), OK)).fetch)
    assert isinstance(result, discord.SyncWebhook), repr(result)
    assert slept == [5]


def test_wait_longer_than_time_sleep_allows(monkeypatch):
    """time.sleep raises OverflowError beyond threading.TIMEOUT_MAX."""
    slept = []
    now = fake_time(monkeypatch, slept.append)
    in_thread(sync_webhook(FakeSyncSession(limited(1e11), OK)).fetch)
    assert now[0] == pytest.approx(1e11)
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


def test_hook_may_wait_for_another_thread():
    """Threads share the limits, but not the lock. So code inside a request can wait for a thread that sends too."""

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


# -- CrossLoopLock: threads, each with its own event loop and session, and one webhook


@pytest.mark.parametrize('loops', [2, 3])
def test_event_loops_share_a_webhook(loops):
    """The first loop holds the lock for 1 s while the others start."""
    webhook_id = next(webhook_ids)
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
        thread.join(10)
    assert results == [1] * loops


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


def test_loops_in_many_threads():
    """Threads add loops to the shared dictionary, and drop them, all at the same time."""
    adapter, loops = AsyncWebhookAdapter(), []

    async def main(webhook_id):
        async_context.set(adapter)
        await asyncio.gather(*(fetch(FakeSession((200, {}, BODY)), webhook_id) for _ in range(3)))
        await fetch(FakeSession((200, quota(0, 60), BODY)), webhook_id)

    def worker(n):
        for i in range(25):
            loop = asyncio.new_event_loop()
            loops.append(weakref.ref(loop))
            loop.run_until_complete(main(1000 * n + i))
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
def test_log_handler_sends_to_the_limited_webhook(monkeypatch, is_limited):
    """The handler must not hang, or call itself without end."""
    fake_time(monkeypatch)

    class Session(FakeSyncSession):
        def request(self, *args, **kwargs):
            self.sent.append(None)
            return sync_response(*(limited(1) if is_limited(len(self.sent)) else OK))

    session = Session()
    webhook = sync_webhook(session)
    with WebhookLogHandler(webhook):
        result = in_thread(webhook.fetch)
    # It ends with the data, or with an error after 5 tries, and sends at most 5 warnings of 5 tries each.
    assert isinstance(result, (discord.SyncWebhook, discord.HTTPException)), repr(result)
    assert len(session.sent) <= 30


@pytest.mark.parametrize('nested_reply', [(200, quota(0, 5), BODY), (404, JSON, '{}')], ids=['limited', 'fails'])
def test_log_handler_waits_for_the_limit(monkeypatch, nested_reply):
    """What the handler sends waits too. Whatever it gets, nothing is sent early."""
    fake_time(monkeypatch)
    session = FakeSyncSession(limited(5), nested_reply, OK)
    webhook = sync_webhook(session)

    def main():
        try:
            webhook.fetch()
        except discord.NotFound:
            webhook.fetch()

    with WebhookLogHandler(webhook):
        in_thread(main)
    assert session.sent == ([0, 5, 10] if nested_reply[0] == 200 else [0, 5, 5])


def test_request_from_inside_a_request():
    """Code that runs inside a request, such as a response hook or a signal handler, sends one too."""

    class Session(FakeSyncSession):
        def request(self, *args, **kwargs):
            if not self.sent:
                self.sent.append(None)
                webhook.fetch()
            return super().request(*args, **kwargs)

    webhook = sync_webhook(Session(OK, OK))
    assert isinstance(in_thread(webhook.fetch), discord.SyncWebhook)


# -- FalsyResponse


@pytest.mark.parametrize(
    'reply, expected', [((503, JSON, '{}'), discord.DiscordServerError), (limited(1), discord.HTTPException)]
)
def test_error_after_the_last_try(monkeypatch, reply, expected):
    fake_time(monkeypatch)
    result = in_thread(sync_webhook(FakeSyncSession(*[reply] * 5)).fetch)
    assert isinstance(result, expected), repr(result)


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
def test_odd_error_body(body):
    @run
    async def main():
        with pytest.raises(discord.NotFound):
            await fetch(FakeSession((404, JSON, body)))

    main()


def test_deeply_nested_error_body():
    """Deeper than the recursion limit. The JSON parser of new Python versions accepts this."""
    nested = 1
    for _ in range(5000):
        nested = {'a': nested}
    error = discord.HTTPException(FakeResponse(400, {}, ''), {'message': 'no', 'errors': nested})
    assert error.text == 'no'
    assert discord.HTTPException(FakeResponse(400, {}, ''), ['a']).text == "['a']"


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
    error = discord.HTTPException(FakeResponse(400, {}, ''), body)
    code = body.get('code', 0) if isinstance(body, dict) else 0
    assert (error.text, error.code) == (text, code)
    assert str(error) == f'400 fake (error code: {code})' + (f': {text}' if text else '')


# -- Bad429Body


BAD_429 = [
    HTML_429,
    *((429, HTML_429[1] | JSON, body) for body in ('{"retry_after": null}', '{"retry_after": "1"}', '{}', *ODD_BODIES)),
]


@pytest.mark.parametrize('reply', BAD_429, ids=lambda reply: reply[2])
def test_429_without_a_time_async(reply):
    @run
    async def main():
        with pytest.raises(discord.HTTPException):
            await fetch(FakeSession(reply))

    main()


@pytest.mark.parametrize('reply', BAD_429, ids=lambda reply: reply[2])
def test_429_without_a_time_sync(monkeypatch, reply):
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


def no_endless_sleep(delay):
    assert delay < 1e6


@pytest.mark.parametrize('value', ODD_TIMES.values(), ids=ODD_TIMES)
@pytest.mark.parametrize('decoder', ['json', 'orjson'])
def test_odd_retry_after_async(monkeypatch, value, decoder):
    """The caller gets an error, and the next request is not held up.

    orjson, from the `speed` extra, refuses a body with a number that is not finite.
    """
    monkeypatch.setattr(utils, '_from_json', pytest.importorskip(decoder).loads)
    refused = decoder == 'orjson' and value != 'true'

    @run
    async def main():
        session = FakeSession(odd_429(value), OK, OK)
        with pytest.raises(json.JSONDecodeError if refused else discord.HTTPException):
            await asyncio.wait_for(fetch(session), 60)
        await asyncio.wait_for(fetch(session), 60)

    main()


@pytest.mark.parametrize('value', ODD_TIMES.values(), ids=ODD_TIMES)
def test_odd_retry_after_sync(monkeypatch, value):
    fake_time(monkeypatch, no_endless_sleep)
    webhook = sync_webhook(FakeSyncSession(odd_429(value), OK))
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
def test_odd_header_async(headers):
    """Discord handled the request. An odd header must not turn that into an error or a hang."""

    @run
    async def main():
        session = FakeSession((200, {**JSON, 'X-Ratelimit-Remaining': '0', **headers}, BODY), OK)
        await asyncio.wait_for(fetch(session), 60)
        await asyncio.wait_for(fetch(session), 60)

    main()


@pytest.mark.parametrize('headers', ODD_HEADERS.values(), ids=ODD_HEADERS)
def test_odd_header_sync(monkeypatch, headers):
    fake_time(monkeypatch, no_endless_sleep)
    webhook = sync_webhook(FakeSyncSession((200, {**JSON, 'X-Ratelimit-Remaining': '0', **headers}, BODY), OK))
    for _ in range(2):
        result = in_thread(webhook.fetch)
        assert isinstance(result, discord.SyncWebhook), repr(result)


# -- LimitHeaderLost


@pytest.mark.parametrize('status', [200, 429])
def test_timeout_after_the_headers(status):
    """The headers say that no requests are left. A timeout while the body arrives must not lose that."""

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


def test_headers_of_a_429_that_is_not_retried(monkeypatch):
    """They say that no requests are left. The next request must wait."""
    fake_time(monkeypatch)
    headers = {**HTML_429[1], 'X-Ratelimit-Remaining': '0', 'X-Ratelimit-Reset-After': '5'}
    session = FakeSyncSession((429, headers, HTML_429[2]), OK)
    webhook = sync_webhook(session)

    def main():
        try:
            webhook.fetch()
        except discord.HTTPException:
            webhook.fetch()

    in_thread(main)
    assert session.sent == [0, 5]


@run
async def test_later_time_in_the_headers_async():
    """A 429 names two times: 5 s in the headers, 1 s in the body. The later one counts."""
    session = FakeSession(limited(1, quota(0, 5)), OK)
    await fetch(session)
    assert session.sent[1] - session.sent[0] >= 5


def test_later_time_in_the_headers_sync(monkeypatch):
    fake_time(monkeypatch)
    session = FakeSyncSession(limited(1, quota(0, 5)), OK)
    in_thread(sync_webhook(session).fetch)
    assert session.sent == [0, 5]


@pytest.mark.parametrize('headers', ODD_HEADERS.values(), ids=ODD_HEADERS)
def test_429_with_an_odd_header_is_retried(monkeypatch, headers):
    """The body has a usable time, so an odd header must not become an error."""
    reply = limited(1, {**JSON, 'X-Ratelimit-Remaining': '0', **headers})

    @run
    async def main():
        session = FakeSession(reply, OK)
        await asyncio.wait_for(fetch(session), 60)
        assert 1 <= session.sent[1] < 1.1

    main()
    fake_time(monkeypatch, no_endless_sleep)
    assert isinstance(in_thread(sync_webhook(FakeSyncSession(reply, OK)).fetch), discord.SyncWebhook)


# -- ResetErrno


def connection_reset(number):
    """What aiohttp raises. The number is 104 on Linux, 54 on macOS, and 22 or 10054 on Windows."""
    error = aiohttp.ClientOSError(number, 'Connection reset by peer')
    error.__cause__ = ConnectionResetError(number, 'Connection reset by peer')
    return error


@pytest.mark.parametrize('number', [22, 54, 104, 10054])
def test_get_is_repeated_after_a_reset(number):
    @run
    async def main():
        session = FakeSession(*[connection_reset(number)] * 4, OK)
        await fetch(session)
        assert session.sent == [0, 1, 4, 9, 16]
        with pytest.raises(aiohttp.ClientOSError):
            await fetch(FakeSession(*[connection_reset(number)] * 5))

    main()


@run
async def test_failed_connect_of_a_post_is_not_repeated():
    """The POST may have been handled: the server can answer with a redirect, and the new address can't be reached."""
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
