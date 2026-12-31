"""The same HTTPClient in a second asyncio.run().

`Client.clear()` allows that. The client starts again without knowledge: Discord may answer with a 429 if the last window is
still open, but nothing that the old loop left behind disturbs the new one.
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable
from unittest.mock import Mock, patch

import pytest

from discord.http import HTTPClient

from harness import FakeDiscord, FakeResponse, FakeSession, client, run, send
from test_repro import now, outcome


class Restarted:
    """Runs functions in one event loop after the other, all with the same HTTPClient."""

    def __init__(self, server: FakeDiscord) -> None:
        self.server = server
        self.http: Any = None

    async def handler(self, url: str) -> Any:
        await asyncio.sleep(0.1)
        return FakeResponse(200, {}, {}) if url == 'GET /users/@me' else self.server.handle(url)

    async def login(self) -> None:
        if self.http is None:
            self.http = client(self.handler)
            self.http.connector = Mock(closed=False)
        with patch('aiohttp.ClientSession', lambda **kwargs: FakeSession(self.handler)):
            await self.http.static_login('token')

    def run(self, main: Callable[[HTTPClient], Awaitable[Any]], **kwargs: Any) -> Any:
        async def inner():
            await self.login()
            return await main(self.http)

        return run(inner, **kwargs)


def test_window_that_is_still_open():
    server = FakeDiscord(2, 60)
    bot = Restarted(server)

    async def main(http):
        await asyncio.gather(http.request(send()), http.request(send()))

    async def second(http):
        await main(http)
        assert now() == pytest.approx(60, abs=1)

    bot.run(main)
    bot.run(second, start=20)
    assert server.count('429') == 1, server.log


def test_window_that_ended_in_between():
    server = FakeDiscord(2, 60)
    bot = Restarted(server)

    async def main(http):
        start = now()
        await asyncio.gather(http.request(send()), http.request(send()))
        assert now() - start < 1

    bot.run(main)
    bot.run(main, start=100)
    assert server.count('429') == 0, server.log


@pytest.mark.parametrize('cancel', [True, False], ids=['like asyncio.run', 'closed at once'])
def test_requests_of_the_old_loop_are_gone(cancel):
    """The old loop ends with requests that wait and that are on their way. The new one starts with every token."""
    server = FakeDiscord(2, 5)
    bot = Restarted(server)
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
        await asyncio.gather(*(http.request(send(channel)) for channel in (1, 1, 2, 2)))
        assert now() < 101

    bot.run(first, cancel=cancel)
    bot.run(second, start=100)
    assert server.count('429') == 0, server.log


def test_global_limit_of_the_old_loop():
    """The clock of the new loop can start anywhere, so the end of the old limit means nothing there."""
    server = FakeDiscord(5, 5)
    bot = Restarted(server)

    async def first(http):
        server.global_until = 1000
        assert await outcome(asyncio.wait_for(http.request(send(1)), 2)) == 'TimeoutError'

    async def second(http):
        server.global_until = 0
        await http.request(send(2))
        assert now() < 1

    bot.run(first)
    bot.run(second)


def test_second_login_in_the_same_loop():
    """The timers and the clock are the same, so the client goes on with what it knows."""
    server = FakeDiscord(2, 60)
    bot = Restarted(server)

    async def main(http):
        await asyncio.gather(http.request(send()), http.request(send()))
        await bot.login()
        await http.request(send())
        assert now() == pytest.approx(60, abs=1)

    bot.run(main)
    assert server.count('429') == 0, server.log


def test_global_limit_after_a_second_login_in_the_same_loop():
    server = FakeDiscord(5, 5)
    bot = Restarted(server)

    async def main(http):
        server.global_until = 10
        assert await outcome(asyncio.wait_for(http.request(send(1)), 2)) == 'TimeoutError'
        await bot.login()
        await http.request(send(2))
        assert now() == pytest.approx(10, abs=0.5)

    bot.run(main)
    assert server.count('global 429') == 1, server.log
