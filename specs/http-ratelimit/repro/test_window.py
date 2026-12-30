"""When does the current window end? Cases that are not separate bugs of today's code, but that a fix must get right."""

from __future__ import annotations

import asyncio
import math

import pytest

from harness import FakeDiscord, FakeResponse, client, ok, run, send
from test_guards import slow_then_fast
from test_repro import now


def test_old_timer_does_not_end_the_next_window():
    """The next window began before our timer for the last one fired. That timer must be gone, or 5 more are sent."""

    async def main():
        server = FakeDiscord(5, 5)
        http = client(slow_then_fast(server, 0.2, 0.05, 5))
        for _ in range(4):  # Discord's window: 0 to 5 s. Our timer: 5.2 s.
            await http.request(send())
        await asyncio.sleep(5.05 - now())
        await http.request(send())  # opens Discord's next window: 5.05 to 10.05 s
        await asyncio.sleep(5.4 - now())
        await asyncio.gather(*(http.request(send()) for _ in range(9)))
        assert now() == pytest.approx(10, abs=0.5)
        assert server.count('429') == 0, server.log

    run(main)


def test_one_slow_reply_delays_nobody():
    """The first reply of the window is fast, the second one takes 3 s. The window still ends after 5 s."""

    async def main():
        server = FakeDiscord(2, 5)
        delays = iter([0.0, 3.0])

        async def handler(url):
            reply = server.handle(url)
            await asyncio.sleep(next(delays, 0.0))
            return reply

        http = client(handler)
        await asyncio.gather(*(http.request(send()) for _ in range(3)))
        assert now() < 5.1
        assert server.count('429') == 0, server.log

    run(main)


def test_late_reply_does_not_use_up_the_next_window():
    """A reply says "0 left" about the last window. The current one has tokens."""

    async def main():
        server = FakeDiscord(3, 5)
        delays = iter([0.0, 0.0, 2.5])

        async def handler(url):
            reply = server.handle(url)
            await asyncio.sleep(next(delays, 0.0))
            return reply

        http = client(handler)
        for _ in range(2):
            await http.request(send())
        await asyncio.sleep(4)
        late = asyncio.create_task(http.request(send()))  # arrives at 6.5 s
        await asyncio.sleep(2)
        await http.request(send())  # opens the next window: 6 to 11 s
        await late
        await http.request(send())
        assert now() < 7
        assert server.count('429') == 0, server.log

    run(main)


def test_retry_after_a_late_reply():
    """A 502 says "0 left" about the last window. Its retry waits for the backoff, not for the end of the current window."""

    async def main():
        server = FakeDiscord(3, 5)
        sent = []

        async def handler(url):
            sent.append(now())
            reply = server.handle(url)
            if len(sent) == 3:
                await asyncio.sleep(3)  # sent at 4 s, arrives at 7 s
                return FakeResponse(502, reply.headers, {})
            return reply

        http = client(handler)
        for _ in range(2):
            await http.request(send())
        await asyncio.sleep(4)
        late = asyncio.create_task(http.request(send()))
        await asyncio.sleep(2)
        await http.request(send())  # opens the next window: 6 to 11 s
        await late
        assert sent == pytest.approx([0, 0, 4, 6, 8], abs=0.1)

    run(main)


@pytest.mark.parametrize('first, second', [(1, 5), (5, 1)])
def test_reset_that_moves(first, second):
    """Two replies name different ends, and neither window was over when the other reply was made. The later end counts."""

    async def main():
        sent = []
        replies = [(0.2, ok(2, 0, second)), (0.1, ok(2, 1, first))]

        async def handler(url):
            sent.append(now())
            if not replies:
                return ok(2, 1, 5)
            delay, reply = replies.pop()
            await asyncio.sleep(delay)
            return reply

        http = client(handler)
        http.get_ratelimit(f'{send().key}:1').limit = 2
        http.get_ratelimit(f'{send().key}:1').remaining = 2
        await asyncio.gather(*(http.request(send()) for _ in range(3)))
        assert 5 <= sent[2] < 5.3

    run(main)


def test_reset_that_moves_back():
    """A reply that names an earlier end must not make the next one look like a new window. That would free 2 tokens."""

    async def main():
        sent = []
        replies = [(100, None), (100, None), (3, None), (0.2, ok(5, 3, 1)), (0.1, ok(5, 4, 8))]

        async def handler(url):
            sent.append(now())
            if not replies:
                return ok(5, 4, 5)
            delay, reply = replies.pop()
            await asyncio.sleep(delay)
            return reply or ok(5, 2, 5)

        http = client(handler)
        http.get_ratelimit(f'{send().key}:1').limit = 5
        http.get_ratelimit(f'{send().key}:1').remaining = 5
        tasks = [asyncio.create_task(http.request(send())) for _ in range(6)]
        await asyncio.sleep(7)
        assert len(sent) == 5
        await asyncio.gather(*tasks)

    run(main)


@pytest.mark.parametrize('digits', [3, 0], ids=['milliseconds', 'whole seconds'])
def test_window_that_begins_when_the_last_one_ends(digits):
    """Rounded times can make the first reply of a window look older than the end of the last one. It still counts."""

    async def main():
        server = FakeDiscord(2, 5)
        calls = 0

        async def handler(url):
            nonlocal calls
            calls += 1
            if calls == 3:
                await asyncio.sleep(0.3 if digits == 0 else 0)
            reply = server.handle(url)
            end = float(reply.headers['X-Ratelimit-Reset'])
            if digits == 0:
                end = math.ceil(end) if calls < 3 else math.floor(end)
            elif calls == 3:
                end -= 0.001
            reply.headers['X-Ratelimit-Reset'] = f'{end:.{digits}f}'
            return reply

        http = client(handler)
        await asyncio.sleep(0.1)
        for _ in range(3):
            await http.request(send())
        first = server.log[2][0]
        await http.request(send())
        await http.request(send())
        assert server.count('429') == 0, server.log
        assert server.log[4][0] == pytest.approx(first + 5, abs=0.1)

    run(main)
