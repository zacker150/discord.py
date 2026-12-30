"""What works today and a fix must keep. Passes with and without fix.patch."""

from __future__ import annotations

import asyncio
from typing import Any, List

import pytest

from discord.http import Route

from harness import FakeDiscord, FakeResponse, bucket_headers, client, ok, run, send, too_many
from test_repro import now, outcome


@pytest.mark.parametrize('errno, times', [(54, 5), (10054, 5), (104, 1)])
def test_post_after_connection_reset(errno, times):
    """The server may have handled the POST. No platform may repeat it more often than today."""

    async def main():
        calls = 0

        async def handler(url):
            nonlocal calls
            calls += 1
            raise ConnectionResetError(errno, 'Connection reset by peer')

        assert await outcome(client(handler).request(send())) == 'ConnectionResetError'
        assert calls == times

    run(main)


def test_sub_ratelimit_blocks_nobody_else():
    """A 429 with tokens left is about a hidden limit of that request only."""

    async def main():
        sent: List[float] = []
        replies = [too_many(50, bucket_headers(5, 3, 600))]

        async def handler(url):
            sent.append(now())
            return replies.pop() if replies else ok(5, 0, 5)

        http = client(handler)
        http.get_ratelimit(f'{send().key}:1').limit = 5
        http.get_ratelimit(f'{send().key}:1').remaining = 5
        limited = asyncio.create_task(http.request(send()))
        await asyncio.sleep(1)
        await http.request(send())
        await http.request(send())
        await limited
        assert sent == pytest.approx([0, 1, 6, 50], abs=0.1)

    run(main)


def test_global_limit_ends_on_time():
    """An empty bucket (600 s) must not make the global limit (2 s) longer for other buckets."""

    async def main():
        replies = [too_many(2, bucket_headers(5, 0, 600), is_global=True)]

        async def handler(url):
            return replies.pop() if replies else ok(5, 4, 5)

        http = client(handler)
        first = asyncio.create_task(http.request(send(1)))
        await asyncio.sleep(1)
        await http.request(send(2))
        assert now() == pytest.approx(2, abs=0.01)
        first.cancel()

    run(main)


@pytest.mark.parametrize('status', [502, 429])
def test_no_long_wait_after_the_last_try(status):
    """After the fifth try there is nothing left to wait for."""

    async def main():
        calls = 0

        async def handler(url):
            nonlocal calls
            calls += 1
            headers = bucket_headers(5, 0, 600) if calls == 5 else {}
            return FakeResponse(status, headers, {'retry_after': 1})

        task = asyncio.create_task(outcome(client(handler).request(send())))
        await asyncio.sleep(40)
        assert calls == 5
        # Today the request also sleeps in __aexit__, so only look at a fixed library
        if not hasattr(client(handler).get_ratelimit('x'), '_sleeping'):
            assert task.done()
        task.cancel()

    run(main)


@pytest.mark.parametrize(
    'status, name', [(403, 'Forbidden'), (404, 'NotFound'), (503, 'DiscordServerError'), (400, 'HTTPException')]
)
def test_errors(status, name):
    async def main():
        async def handler(url):
            return FakeResponse(status, bucket_headers(5, 4, 5), {'message': 'no'})

        assert await outcome(client(handler).request(send())) == name

    run(main)


def test_cloudflare_ban_is_not_retried():
    async def main():
        calls: List[Any] = []

        async def handler(url):
            calls.append(url)
            reply = too_many(1)
            del reply.headers['Via']
            return reply

        assert await outcome(client(handler).request(send())) == 'HTTPException'
        assert len(calls) == 1

    run(main)


def test_waiters_are_served_in_order():
    async def main():
        server = FakeDiscord(2, 5)
        order: List[int] = []

        async def handler(url):
            order.append(int(url.rsplit('/', 1)[1]))
            await asyncio.sleep(0.1)
            return server.handle('same')

        http = client(handler)
        await asyncio.gather(*(http.request(Route('GET', f'/x/{i}', metadata=None)) for i in range(1)))
        tasks = [asyncio.create_task(http.request(Route('GET', '/x/{i}', i=i))) for i in range(7)]
        await asyncio.gather(*tasks)
        assert order == [0, 0, 1, 2, 3, 4, 5, 6]

    run(main)


def test_woken_waiter_passes_its_token_on():
    """The waiter is woken and cancelled in the same moment. The next one gets the token."""

    async def main():
        http = client(lambda url: None)  # type: ignore
        bucket = http.get_ratelimit('x')
        await bucket.acquire()
        first, second = (asyncio.create_task(bucket.acquire()) for _ in range(2))
        await asyncio.sleep(1)
        if hasattr(bucket, 'release'):
            bucket.release()
        else:  # today's code
            await bucket.__aexit__(None, None, None)  # type: ignore
        first.cancel()
        await asyncio.sleep(0.1)
        assert second.done()

    run(main)


def slow_then_fast(server, slow, fast, until):
    """A handler whose replies take ``slow`` seconds until the time ``until``, and ``fast`` seconds after it."""

    async def handler(url):
        reply = server.handle(url)
        await asyncio.sleep(slow if now() < until else fast)
        return reply

    return handler


def test_next_window_begins_before_our_timer():
    """Slow replies make our timer late. A reply of Discord's next window arrives before it fires: 4 of 5 are left."""

    async def main():
        server = FakeDiscord(5, 5)
        http = client(slow_then_fast(server, 0.2, 0.05, 5))
        for _ in range(4):  # Discord's window: 0 to 5 s. Our timer: 5.2 s.
            await http.request(send())
        await asyncio.sleep(5.05 - now())
        await http.request(send())  # opens Discord's next window: 5.05 to 10.05 s
        await asyncio.sleep(5.4 - now())
        await asyncio.gather(*(http.request(send()) for _ in range(4)))
        assert server.log[-1][0] < 6
        assert server.count('429') == 0, server.log

    run(main)


def test_late_reply_of_a_window_that_is_over():
    """A reply says "0 left for 3 s", but it took 4 s to arrive. Our timer has ended that window already."""

    async def main():
        server = FakeDiscord(2, 5)
        http = client(slow_then_fast(server, 0, 0, 0))
        await http.request(send())
        await asyncio.sleep(2)
        http._HTTPClient__session.handler = slow_then_fast(server, 4, 0, 5)  # type: ignore
        await http.request(send())
        start = now()
        await http.request(send())
        assert now() - start < 0.1
        assert server.count('429') == 0, server.log

    run(main)


def test_route_with_two_buckets():
    """One route can have several buckets: deleting old messages is one. Its long window is not the other one's."""

    async def main():
        server = FakeDiscord(5, 1)
        replies = [ok(30, 28, 120, 'other')]

        async def handler(url):
            await asyncio.sleep(0.1)
            return replies.pop() if replies else server.handle(url)

        http = client(handler)
        for _ in range(20):
            await http.request(send())
        assert now() < 10
        assert server.count('429') == 0, server.log

    run(main)
