"""More checks of the proposed fix, fix.patch. They are skipped unless it is applied."""

from __future__ import annotations

import asyncio
import gc
import sys
import weakref
from concurrent.futures import ThreadPoolExecutor

import discord
import pytest
from discord.webhook.async_ import AsyncWebhookAdapter, async_context
from test_webhook_ratelimit import BODY, OK, FakeResponse, FakeSession, fetch, limited, quota, run

pytestmark = pytest.mark.skipif(not hasattr(discord.utils, '_parse_retry_after'), reason='needs fix.patch')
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
        sent, released = [], []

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

        release = asyncio.Lock.release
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
        assert len(released) == len(sent)  # each call that got the lock released it once

    main()


def test_loops_in_many_threads():
    """Threads add loops to the shared dictionary, and drop them, all at the same time."""
    adapter, loops = AsyncWebhookAdapter(), []

    async def main():
        async_context.set(adapter)
        await asyncio.gather(*(fetch(FakeSession((200, {}, BODY))) for _ in range(3)))
        await fetch(FakeSession((200, quota(0, 60), BODY)))  # leaves a timer behind

    def worker(n):
        for i in range(25):
            loop = asyncio.new_event_loop()
            loops.append(weakref.ref(loop))
            loop.run_until_complete(main())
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
