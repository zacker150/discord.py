"""Tests how webhooks handle rate limits, errors and interruptions. Only the network and the clock are fake.

The sections have the names of the bugs in specs/webhook-ratelimit/README.md.
"""

from __future__ import annotations

import asyncio
import threading

import pytest

import discord
from discord.webhook import async_ as async_module
from discord.webhook.async_ import async_context
from fake_webhooks import (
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
    run,
    sync_webhook,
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
    # The limit is stored once the body has arrived.
    limit_known = point not in ('enter', 'body', 'wait after reset')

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
