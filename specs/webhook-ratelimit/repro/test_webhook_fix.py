"""More checks of the proposed fix, fix.patch. They are skipped unless it is applied."""

from __future__ import annotations

import asyncio
import gc
import sys
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor

import discord
import pytest
from discord.webhook import async_ as async_module
from discord.webhook.async_ import AsyncWebhookAdapter, async_context
from test_webhook_ratelimit import (
    BODY,
    OK,
    FakeResponse,
    FakeSession,
    FakeSyncSession,
    fake_time,
    fetch,
    in_thread,
    limited,
    quota,
    run,
    sync_webhook,
)

pytestmark = pytest.mark.skipif(not hasattr(async_module, '_ResetTimes'), reason='needs fix.patch')
native_sleep = asyncio.sleep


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
                    raise ConnectionResetError(104, 'reset')
                if point == 'wait after 429':
                    return Response(*limited(1, quota(0, 5)))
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


def test_deeply_nested_error_body():
    """Deeper than the recursion limit. The JSON parser of new Python versions accepts this."""
    nested = 1
    for _ in range(5000):
        nested = {'a': nested}
    error = discord.HTTPException(FakeResponse(400, {}, ''), {'message': 'no', 'errors': nested})  # type: ignore
    assert error.text == 'no'
    assert discord.HTTPException(FakeResponse(400, {}, ''), ['a']).text == "['a']"  # type: ignore


def test_past_times_are_dropped():
    resets = async_module._ResetTimes()
    for n in range(1000):
        resets.delay_by(n, 5, now=n)
    assert set(resets._times) == set(range(995, 1000))


@run
async def test_finished_call_returns_at_once_async():
    await fetch(FakeSession((200, quota(0, 60), BODY)))
    with pytest.raises(discord.HTTPException):
        await asyncio.wait_for(fetch(FakeSession((404, quota(0, 60), '{}')), 2), 1)
    assert asyncio.get_running_loop().time() < 1


def test_finished_call_returns_at_once_sync(monkeypatch):
    now = fake_time(monkeypatch)
    assert isinstance(in_thread(sync_webhook(FakeSyncSession((200, quota(0, 60), BODY))).fetch), discord.SyncWebhook)
    assert now[0] == 100


def test_wait_longer_than_time_sleep_allows(monkeypatch):
    """time.sleep raises OverflowError beyond threading.TIMEOUT_MAX."""
    longest = []
    now = fake_time(monkeypatch, longest.append)
    in_thread(sync_webhook(FakeSyncSession(limited(1e11), OK)).fetch)
    assert now[0] == pytest.approx(1e11 + 100)
    assert max(longest) <= threading.TIMEOUT_MAX


def test_no_wait_after_the_last_try(monkeypatch):
    now = fake_time(monkeypatch)
    result = in_thread(sync_webhook(FakeSyncSession(*[limited(5)] * 5)).fetch)
    assert isinstance(result, discord.HTTPException)
    assert now[0] == 100 + 4 * 5
