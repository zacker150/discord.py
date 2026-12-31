"""The same HTTPClient in a second asyncio.run(). The branch fix/gateway-client makes that possible for a Client.

Discord doesn't know that the event loop is a new one: limits that it still enforces must not be forgotten. Nothing that
the old loop left behind may disturb the new one.
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable

import pytest

from discord.http import HTTPClient

from harness import FakeDiscord, client, run, send
from test_repro import now, outcome


class Reopened:
    """Runs functions in one event loop after the other, all with the same HTTPClient."""

    def __init__(self, server: FakeDiscord, **kwargs: Any) -> None:
        self.server, self.kwargs = server, kwargs
        self.http: Any = None

    async def handler(self, url: str) -> Any:
        await asyncio.sleep(0.1)
        return self.server.handle(url)

    def run(self, main: Callable[[HTTPClient], Awaitable[Any]], **kwargs: Any) -> Any:
        async def inner():
            if self.http is None:
                self.http = client(self.handler, **self.kwargs)
            self.http._global_over = asyncio.Event()  # HTTPClient.static_login does this in today's code
            self.http._global_over.set()
            return await main(self.http)

        return run(inner, **kwargs)


def test_empty_bucket_stays_empty():
    server = FakeDiscord(2, 60)
    bot = Reopened(server)

    async def first(http):
        await asyncio.gather(http.request(send()), http.request(send()))

    async def second(http):
        await asyncio.gather(http.request(send()), http.request(send()))
        assert now() == pytest.approx(60, abs=1)

    bot.run(first)
    bot.run(second, start=20)
    assert server.count('429') == 0, server.log


def test_window_that_ended_in_between():
    server = FakeDiscord(2, 60)
    bot = Reopened(server)

    async def main(http):
        start = now()
        await asyncio.gather(http.request(send()), http.request(send()))
        assert now() - start < 1

    bot.run(main)
    bot.run(main, start=100)
    assert server.count('429') == 0, server.log


def test_global_limit_goes_on():
    server = FakeDiscord(5, 5)
    server.global_until = 30
    bot = Reopened(server)

    async def first(http):
        assert await outcome(asyncio.wait_for(http.request(send(1)), 2)) == 'TimeoutError'

    async def second(http):
        await http.request(send(2))
        assert now() == pytest.approx(30, abs=1)

    bot.run(first)
    bot.run(second, start=10)
    assert server.count('global 429') == 1, server.log


@pytest.mark.parametrize('cancel', [True, False], ids=['like asyncio.run', 'closed at once'])
def test_requests_of_the_old_loop_are_gone(cancel):
    """The old loop ends with requests that wait and that are on their way. The new one starts with every token."""
    server = FakeDiscord(2, 5)
    bot = Reopened(server)
    left = []  # keeps the old tasks alive, so that they can't clean up

    async def first(http):
        await http.request(send(1))
        await http.request(send(2))
        await asyncio.sleep(10)  # both windows end
        for channel in (1, 1, 1, 2):
            left.append(asyncio.create_task(outcome(http.request(send(channel)))))
        await asyncio.sleep(0.05)
        assert sum(bucket.outgoing for bucket in set(http._buckets.values())) == 3

    async def second(http):
        http.get_ratelimit('H:1')
        for bucket in http._buckets.values():
            assert (bucket.outgoing, len(bucket._pending_requests)) == (0, 0)
        await asyncio.gather(*(http.request(send(channel)) for channel in (1, 1, 2, 2)))
        assert now() < 101

    bot.run(first, cancel=cancel)
    bot.run(second, start=100)
    assert server.count('429') == 0, server.log


def test_new_loop_waits_for_nobody_of_the_old_one():
    """After a 429, one request asks how many are left. The old loop ends before its reply comes."""
    server = FakeDiscord(2, 5)
    server.bucket_of = lambda url: ('H', 'x')  # type: ignore
    server.buckets['x'] = (2, 5.0)  # somebody else has used the first window
    bot = Reopened(server)
    left = []

    async def first(http):
        left.append(asyncio.create_task(outcome(http.request(send()))))
        await asyncio.sleep(5.05)

    async def second(http):
        await asyncio.gather(*(http.request(send()) for _ in range(2)))
        assert now() < 101

    bot.run(first)
    bot.run(second, start=100)


def test_two_routes_keep_sharing_one_bucket():
    """When a hash changes while requests are on their way, two keys can lead to one object. Don't split it."""
    server = FakeDiscord(5, 60)
    bot = Reopened(server)

    async def first(http):
        await http.request(send())
        http._buckets['OLD:1'] = http._buckets['H:1']

    async def second(http):
        await http.request(send())
        assert http._buckets['OLD:1'] is http._buckets['H:1']

    bot.run(first)
    bot.run(second, start=10)
