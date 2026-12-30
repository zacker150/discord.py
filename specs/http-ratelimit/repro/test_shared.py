"""Several routes that share one bucket. Each starts with its own limiter, because nobody knows yet that they share it."""

from __future__ import annotations

import asyncio
import collections
from typing import List

import pytest

from discord.http import Route

from harness import FakeDiscord, client, run
from test_repro import now, outcome

SEND = ('POST', '/channels/{channel_id}/messages')
PINS = ('GET', '/channels/{channel_id}/pins')
TYPING = ('POST', '/channels/{channel_id}/typing')


def route(kind, channel=1):
    return Route(*kind, channel_id=channel)


def shared(limit, window):
    """A server on which all routes of a channel share one bucket."""
    server = FakeDiscord(limit, window)
    server.bucket_of = lambda url: ('H', url.split('/')[2])  # type: ignore
    return server


def slow(server, delays, default=0.1):
    """Each route's first reply takes ``delays[method path end]`` seconds, everything else takes ``default``."""
    delays = dict(delays)

    async def handler(url):
        reply = server.handle(url)
        await asyncio.sleep(delays.pop(url.rsplit('/', 1)[1], default))
        return reply

    return handler


def test_SharedBucketReplaced_first_burst():
    """12 calls on each of 3 routes at once. 429s are possible only until the routes know their hash, and no call fails."""

    async def main():
        server = shared(5, 5)
        http = client(slow(server, {'messages': 0.1, 'pins': 0.2, 'typing': 0.3}))
        calls = [asyncio.create_task(outcome(http.request(route(kind)))) for kind in (SEND, PINS, TYPING) for _ in range(12)]
        assert collections.Counter(await asyncio.gather(*calls)) == {'ok': 36}
        assert max((when for when, _, what in server.log if what == '429'), default=0) < 0.3, server.log
        assert now() < 36

    run(main)


def test_SharedBucketReplaced_other_channel():
    """Two routes learn their hash in channel 1. In channel 2, requests already wait on both routes: they share too."""

    async def main():
        server = shared(1, 5)
        http = client(slow(server, {}, default=0.5))
        tasks = [asyncio.create_task(http.request(route(kind, 2))) for kind in (SEND, PINS) for _ in range(3)]
        await asyncio.sleep(0.01)
        server.buckets['1'] = (0, 0.0)
        http._HTTPClient__session.handler = slow(server, {}, default=0)  # type: ignore
        tasks += [asyncio.create_task(http.request(route(kind, 1))) for kind in (SEND, PINS)]
        await asyncio.sleep(0.2)
        assert http._bucket_hashes == {route(SEND).key: 'H', route(PINS).key: 'H'}
        await asyncio.gather(*tasks)
        # The first request on each route of channel 2 was sent before anybody knew
        assert [when for when, url, what in server.log if what == '429' and when > 0.1] == [], server.log

    run(main)


async def two_queues(http, server, count=3):
    """A bucket with 1 request per window. PINS knows it and is empty. SEND doesn't know it, and requests wait on both."""
    await http.request(route(PINS))
    tasks: List[asyncio.Task[str]] = []
    for i in range(count):
        for kind in (SEND, PINS):
            tasks.append(asyncio.create_task(outcome(http.request(route(kind))), name=f'{kind[0]} {i}'))
            await asyncio.sleep(0.01)
    return tasks


def test_waiting_requests_move_in_a_fair_order():
    """Requests on both limiters wait in turns. Once they share one, whoever has waited longest is next."""

    async def main():
        server = shared(1, 5)
        order = []

        async def handler(url):
            order.append(asyncio.current_task().get_name())  # type: ignore
            reply = server.handle(url)
            await asyncio.sleep(0.5)
            return reply

        http = client(handler)
        tasks = await two_queues(http, server)
        await asyncio.gather(*tasks)
        assert order[1:3] == ['POST 0', 'POST 0']  # it learns about the bucket from a 429, and tries again
        assert order[3:] == ['GET 0', 'POST 1', 'GET 1', 'POST 2', 'GET 2']
        assert server.count('429') == 1, server.log

    run(main)


def test_moved_request_can_be_cancelled():
    async def main():
        server = shared(1, 5)
        http = client(slow(server, {}))
        tasks = await two_queues(http, server)
        await asyncio.sleep(1)  # they share one limiter now
        start = now()
        tasks[2].cancel()  # the second one on the route that didn't know the bucket
        assert await tasks[2] == 'CancelledError'
        assert await outcome(asyncio.wait_for(asyncio.shield(tasks[4]), 1)) == 'TimeoutError'
        assert now() - start < 1.1
        await asyncio.gather(*tasks)
        assert [what for _, _, what in server.log].count('ok') == 6
        assert now() < 26
        assert server.count('429') == 1, server.log
        await asyncio.sleep(1000)
        assert all(bucket.is_inactive() for bucket in http._buckets.values())

    run(main)


def test_moved_request_respects_the_maximum():
    """The shared bucket is empty for 600 s, more than the maximum of 30 s. Requests that move there raise at once."""

    async def main():
        server = shared(1, 600)
        http = client(slow(server, {}), max_ratelimit_timeout=30)
        await http.request(route(PINS))
        results = await asyncio.gather(*(outcome(http.request(route(SEND))) for _ in range(3)))
        assert results == ['RateLimited'] * 3
        assert now() < 1
        assert server.count('429') == 1, server.log

    run(main)


def test_requests_on_their_way_count_on_the_shared_limiter():
    """A SEND is on its way when PINS finds the bucket. Together they may use 3 tokens, now and in the next window."""

    async def main():
        server = shared(3, 5)
        http = client(slow(server, {'messages': 1}))
        first = asyncio.create_task(http.request(route(SEND)))
        await asyncio.sleep(0.5)
        await http.request(route(PINS))
        await asyncio.sleep(1)  # both are known now
        assert len({id(bucket) for bucket in http._buckets.values()}) == 1
        await asyncio.gather(first, *(http.request(route(kind)) for kind in (SEND, PINS) for _ in range(4)))
        assert server.count('429') == 0, server.log

    run(main)


def test_hash_that_changes_to_a_known_one():
    """A route moves to the bucket of another route. The limiter that is there stays, and both use it."""

    async def main():
        server = shared(2, 5)
        moved = False
        server.bucket_of = lambda url: ('H' if moved or 'pins' in url else 'OLD', 'x' if moved or 'pins' in url else 'y')  # type: ignore
        http = client(slow(server, {}))
        await asyncio.gather(http.request(route(SEND)), http.request(route(PINS)))
        moved = True
        await http.request(route(SEND))
        assert list(http._buckets) == ['H:1']
        await asyncio.gather(*(http.request(route(kind)) for kind in (SEND, PINS) for _ in range(3)))
        assert server.count('429') == 0, server.log

    run(main)


def test_requests_that_move_find_tokens():
    """A reply in channel 1 shows that two routes share their buckets. In channel 2 that helps those who wait, at once."""

    async def main():
        server = shared(5, 5)
        http = client(slow(server, {}, default=0))
        await http.request(route(PINS, 2))
        http._HTTPClient__session.handler = slow(server, {}, default=3)  # type: ignore
        tasks = [asyncio.create_task(http.request(route(SEND, 2))) for _ in range(3)]  # one is on its way, two wait
        await asyncio.sleep(0.5)
        http._HTTPClient__session.handler = slow(server, {}, default=0)  # type: ignore
        await http.request(route(SEND, 1))
        await asyncio.sleep(0.1)
        assert [task.done() for task in tasks] == [False, True, True]
        await asyncio.gather(*tasks)
        assert server.count('429') == 0, server.log

    run(main)


def test_window_of_the_old_bucket_ends():
    """A route moves to a bucket of another route. When the window of its old bucket ends, the new one's goes on."""

    async def main():
        server = shared(3, 5)
        server.bucket_of = lambda url: ('H', 'x') if now() > 1 or 'pins' in url else ('OLD', 'y')  # type: ignore
        http = client(slow(server, {}, default=0.01))
        await http.request(route(SEND))  # 0 to 5 s
        await asyncio.sleep(2)
        await http.request(route(PINS))  # 2 to 7 s
        await http.request(route(SEND))
        await asyncio.sleep(4)
        await asyncio.gather(*(http.request(route(SEND)) for _ in range(3)))
        assert server.count('429') == 0, server.log

    run(main)


def test_old_bucket_is_used_by_another_route():
    """SEND has left the bucket OLD, and PINS uses a new limiter for it. A slow reply on SEND doesn't remove that one."""

    async def main():
        server = shared(5, 5)
        server.bucket_of = lambda url: ('OLD', 'x') if now() < 1 or 'pins' in url else ('H', 'y')  # type: ignore
        http = client(slow(server, {}, default=0.01))
        await http.request(route(SEND))
        await http.request(route(PINS))
        await asyncio.sleep(1)
        http._HTTPClient__session.handler = slow(server, {'messages': 1}, default=0.01)  # type: ignore
        late = asyncio.create_task(http.request(route(SEND)))
        await asyncio.sleep(0)
        await http.request(route(SEND))
        await http.request(route(PINS))
        bucket = http._buckets['OLD:1']
        await late
        assert http._buckets['OLD:1'] is bucket

    run(main)
