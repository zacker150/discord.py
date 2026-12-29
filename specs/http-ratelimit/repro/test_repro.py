"""Each test states what SHOULD happen, so each one fails on the current library code.

Run: python -m pytest -q specs/http-ratelimit/repro
The numbers in seconds are on a fake clock.
"""

from __future__ import annotations

import asyncio
from typing import Any, List

import pytest

from discord.http import Ratelimit, Route

from harness import FakeDiscord, client, ok, run, send, too_many


def now() -> float:
    return asyncio.get_running_loop().time()


async def outcome(coro: Any) -> str:
    try:
        await coro
    except (Exception, asyncio.CancelledError) as e:
        return type(e).__name__
    return 'ok'


# -- the global rate limit --------------------------------------------------------------------------------------------


def test_GlobalCancel():
    """A caller gives up while the global limit is on. Later requests must still go out."""

    async def main():
        server = FakeDiscord(5, 5)
        server.global_until = 10

        async def handler(url):
            return server.handle(url)

        http = client(handler)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(http.request(send(1)), 3)
        await asyncio.wait_for(http.request(send(2)), 3600)

    run(main)


def test_GlobalOverlap():
    """Two requests are told about the global limit: 2 s, then 10 s. Nothing may be sent before 10 s."""

    async def main():
        replies = {'1': (0.1, too_many(2, is_global=True)), '2': (0.2, too_many(10, is_global=True))}
        sent: List[Any] = []

        async def handler(url):
            channel = url.split('/')[2]
            sent.append((now(), channel))
            if channel in replies:
                delay, reply = replies.pop(channel)
                await asyncio.sleep(delay)
                return reply
            return ok(5, 4, 5)

        http = client(handler)
        tasks = [asyncio.create_task(http.request(send(c))) for c in (1, 2)]
        await asyncio.sleep(1)
        tasks.append(asyncio.create_task(http.request(send(3))))
        await asyncio.gather(*tasks)
        assert [s for s in sent if 0.2 < s[0] < 10] == []

    run(main)


def test_GlobalIgnored():
    """Requests that already wait for a token must also respect the global limit."""

    async def main():
        server = FakeDiscord(1, 2)

        async def handler(url):
            await asyncio.sleep(0.1)
            return server.handle(url)

        http = client(handler)
        tasks = [asyncio.create_task(http.request(send(1))) for _ in range(3)]
        await asyncio.sleep(1)
        server.global_until = 30
        tasks.append(asyncio.create_task(http.request(send(2))))  # is told about the global limit
        await asyncio.gather(*tasks)
        assert server.count('global 429') == 1, server.log

    run(main)


def test_GlobalRaises():
    """RateLimited's docs: "This is not raised during global ratelimits." """

    async def main():
        server = FakeDiscord(5, 5)
        server.global_until = 40

        async def handler(url):
            return server.handle(url)

        http = client(handler, max_ratelimit_timeout=30)
        first = asyncio.create_task(outcome(http.request(send(1))))
        await asyncio.sleep(1)
        second = asyncio.create_task(outcome(http.request(send(2))))
        assert [await first, await second] == ['ok', 'ok']
        assert server.count('global 429') == 1

    run(main)


# -- max_ratelimit_timeout --------------------------------------------------------------------------------------------


def test_TimeoutIgnored():
    """The bucket is empty for 600 s, more than the maximum of 30 s: raise without asking Discord again."""

    async def main():
        server = FakeDiscord(1, 600)

        async def handler(url):
            await asyncio.sleep(0.1)
            return server.handle(url)

        http = client(handler, max_ratelimit_timeout=30)
        results = await asyncio.gather(*(outcome(http.request(send())) for _ in range(3)))
        results.append(await outcome(http.request(send())))
        assert results == ['ok', 'RateLimited', 'RateLimited', 'RateLimited']
        assert server.count('429') == 0, server.log

    run(main)


def test_TokensRefused():
    """4 of 5 tokens are left, so the request needn't wait at all."""

    async def main():
        server = FakeDiscord(5, 600)

        async def handler(url):
            return server.handle(url)

        http = client(handler, max_ratelimit_timeout=30)
        results = [await outcome(http.request(send())) for _ in range(5)]
        assert results == ['ok'] * 5

    run(main)


# -- counting tokens --------------------------------------------------------------------------------------------------


def test_InFlight():
    """5 per window. The client sends 10 at once and one more a moment later; it can count them all itself."""

    async def main():
        server = FakeDiscord(5, 5)

        async def handler(url):
            reply = server.handle(url)
            await asyncio.sleep(0.1 * server.count('ok'))
            return reply

        http = client(handler)
        tasks = [asyncio.create_task(http.request(send())) for _ in range(10)]
        await asyncio.sleep(0.35)
        tasks.append(asyncio.create_task(http.request(send())))
        await asyncio.gather(*tasks)
        assert server.count('429') == 0, server.log

    run(main)


def test_StaleReset():
    """A reply from the last window arrives late. It must not end the current window early."""

    async def main():
        server = FakeDiscord(2, 5)
        delays = iter([0.0, 2.0])

        async def handler(url):
            reply = server.handle(url)
            await asyncio.sleep(next(delays, 0.0))
            return reply

        http = client(handler)
        await http.request(send())
        await asyncio.sleep(4)
        slow = asyncio.create_task(http.request(send()))  # answered at 4 s with "1 s left", arrives at 6 s
        await asyncio.sleep(1.5)
        third = asyncio.create_task(http.request(send()))  # opens the next window, 5.5 s to 10.5 s
        await asyncio.sleep(1.6)  # 7.1 s
        rest = [asyncio.create_task(http.request(send())) for _ in range(2)]
        await asyncio.gather(slow, third, *rest)
        assert server.count('429') == 0, server.log

    run(main)


# -- who ends the window ----------------------------------------------------------------------------------------------


def test_SleeperOwnsReset_cancelled():
    """The request that sleeps until the window ends is cancelled. The next one must not wait for a second window."""

    async def main():
        server = FakeDiscord(1, 5)

        async def handler(url):
            return server.handle(url)

        http = client(handler)
        first = asyncio.create_task(outcome(asyncio.wait_for(http.request(send()), 4)))
        await asyncio.sleep(1)
        second = asyncio.create_task(http.request(send()))
        await first
        while server.count('ok') < 2:
            await asyncio.sleep(0.1)
        second.cancel()
        assert now() < 5.5

    run(main)


def test_SleeperOwnsReset_failed():
    """No cancellation: a request fails near the end of the window, then sleeps for a whole new one."""

    async def main():
        server = FakeDiscord(2, 5)
        calls = 0

        async def handler(url):
            nonlocal calls
            calls += 1
            if calls == 2:
                server.handle(url)
                await asyncio.sleep(4)
                raise OSError('connection lost')
            return server.handle(url)

        http = client(handler)
        await http.request(send())
        failed = asyncio.create_task(outcome(http.request(send())))
        await asyncio.sleep(1)
        waiter = asyncio.create_task(http.request(send()))
        while server.count('ok') < 3:
            await asyncio.sleep(0.1)
        when = now()
        await asyncio.gather(failed, waiter)
        assert when < 5.5

    run(main)


def test_CancelSleeps():
    """wait_for(..., 3) must end after 3 s, not after 3 s plus the rest of the window."""

    async def main():
        server = FakeDiscord(2, 600)
        calls = 0

        async def handler(url):
            nonlocal calls
            calls += 1
            if calls == 2:
                await asyncio.sleep(100)
            return server.handle(url)

        http = client(handler)
        await http.request(send())
        start = now()
        await outcome(asyncio.wait_for(http.request(send()), 3))
        assert now() - start < 4

    run(main)


def test_DeadWaiter():
    """A bucket whose only waiter gave up is idle, so it must become removable."""

    async def main():
        bucket = Ratelimit(None)
        await bucket.acquire()
        bucket.remaining = 0
        bucket.expires = now() + 5
        bucket.reset_after = 5
        first = asyncio.create_task(bucket.__aexit__(None, None, None))  # type: ignore
        await asyncio.sleep(1)
        second = asyncio.create_task(bucket.acquire())
        await asyncio.sleep(1)
        second.cancel()
        first.cancel()
        await asyncio.sleep(10000)
        assert bucket.is_inactive()

    run(main)


# -- the table of buckets ---------------------------------------------------------------------------------------------


def test_DiscoveryLost():
    """Two channels use a route for the first time. Each must keep the limiter it started with."""

    async def main():
        server = FakeDiscord(1, 5)

        async def handler(url):
            await asyncio.sleep(0.1)
            return server.handle(url)

        http = client(handler)
        tasks = [asyncio.create_task(http.request(send(c))) for c in (1, 2, 2)]
        await asyncio.sleep(1)
        tasks.append(asyncio.create_task(http.request(send(2))))  # channel 2 is known to be empty
        await asyncio.gather(*tasks)
        assert server.count('429') == 0, server.log

    run(main)


def test_SharedBucketReplaced():
    """Two routes share one Discord bucket. Finding that out must not throw away the limiter in use."""

    async def main():
        server = FakeDiscord(5, 5)
        server.bucket_of = lambda url: ('H', 'shared')  # type: ignore

        async def handler(url):
            await asyncio.sleep(0.1)
            return server.handle(url)

        http = client(handler)
        await http.request(send())
        busy = http._buckets['H:1']
        slow = asyncio.create_task(http.request(send()))
        edit = Route('PATCH', '/channels/{channel_id}/messages', channel_id=1)
        other = asyncio.create_task(outcome(http.request(edit)))
        await asyncio.sleep(0.05)
        assert busy.outgoing == 1
        await asyncio.sleep(0.1)
        assert http._buckets['H:1'] is busy
        await asyncio.gather(slow, other)

    run(main)


def test_EvictsLive():
    """2 per 600 s, like renaming a channel. After 300 idle seconds the bucket is still empty: don't forget it."""

    async def main():
        server = FakeDiscord(2, 600)

        async def handler(url):
            return server.handle(url)

        http = client(handler)
        tasks = [asyncio.create_task(http.request(send(1))) for _ in range(2)]
        await asyncio.sleep(301)
        for channel in range(2, 260):
            http.get_ratelimit(f'other:{channel}')
        tasks.append(asyncio.create_task(http.request(send(1))))
        await asyncio.sleep(1)
        assert server.count('429') == 0, server.log

    run(main)


def test_EvictsWaiting():
    """Part of GlobalIgnored: a request at the global gate isn't counted yet, so its bucket can be removed."""

    async def main():
        server = FakeDiscord(5, 5)

        async def handler(url):
            await asyncio.sleep(1)
            return server.handle(url)

        http = client(handler)
        await http.request(send())
        bucket = http._buckets['H:1']
        await asyncio.sleep(301)
        http._global_over.clear()
        first = asyncio.create_task(http.request(send()))
        await asyncio.sleep(1)
        for channel in range(2, 260):
            http.get_ratelimit(f'other:{channel}')
        second = asyncio.create_task(http.request(send()))
        await asyncio.sleep(1)
        http._global_over.set()
        await asyncio.sleep(0.5)
        assert bucket.outgoing == 2
        await asyncio.gather(first, second)

    run(main)


# -- found on the way, not part of the model ----------------------------------------------------------------------------


@pytest.mark.parametrize('errno', [54, 10054, 104], ids=['macOS', 'Windows', 'Linux'])
def test_ResetNotRetriedOnLinux(errno):
    """ "Connection reset by peer" is retried on macOS and Windows, but its number on Linux is missing."""

    async def main():
        calls = 0

        async def handler(url):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError(errno, 'Connection reset by peer')
            return ok(5, 4, 5)

        await client(handler).request(send())

    run(main)
