"""When does the current window end? Cases that are not separate bugs of today's code, but that a fix must get right."""

from __future__ import annotations

import asyncio
import math

import pytest

from harness import FakeDiscord, FakeResponse, bucket_headers, client, ok, run, send, token, too_many
from test_guards import slow_then_fast
from test_repro import now, outcome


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


def test_next_window_with_rounded_times():
    """A window begins when the last one ends, but its rounded times seem to begin 1 ms earlier. It is a window of its own."""

    async def main():
        def reply(left, reset):
            return FakeResponse(200, {**bucket_headers(5, left, 5), 'X-Ratelimit-Reset': reset}, {})

        replies = [reply(4, '105.000'), reply(4, '109.999')]

        async def handler(url):
            return replies.pop(0)

        http = client(handler)
        await http.request(send())
        await asyncio.sleep(4.99)
        await http.request(send())
        bucket = http._buckets['H:1']
        assert bucket.expires == pytest.approx(9.99, abs=0.01)
        assert (bucket.remaining, bucket._is_unsure, bucket._step) == (4, False, 0)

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


@pytest.mark.parametrize('others', [1, 2], ids=['a token is left', 'none is left'])
def test_retry_after_a_late_reply(others):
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
        for _ in range(others):
            await http.request(send())  # opens the next window: 6 to 11 s
        await late
        assert sent == pytest.approx([0, 0, 4, *[6] * others, 8], abs=0.1)
        assert server.count('429') == 0, server.log

    run(main)


@pytest.mark.parametrize('ends', [(1, 5), (5, 1)], ids=['later', 'earlier'])
@pytest.mark.parametrize('right', [1, 5])
def test_reset_that_moves(ends, right):
    """Two replies of one window name different ends, and one is wrong. At the earlier one, a single request asks."""

    async def main():
        sent = []
        replies = [(0.2, ok(3, 0, ends[1])), (0.1, ok(3, 1, ends[0])), (0.05, ok(3, 2, right))]

        async def handler(url):
            sent.append(now())
            if replies:
                delay, reply = replies.pop()
                await asyncio.sleep(delay)
                return reply
            await asyncio.sleep(0.1)
            if now() < right:
                return too_many(right - now(), bucket_headers(3, 0, right - now()))
            return ok(3, 2, right + 5 - now())

        http = client(handler)
        http.get_ratelimit(f'{send().key}:1').limit = 3
        http.get_ratelimit(f'{send().key}:1').remaining = 3
        await asyncio.gather(*(http.request(send()) for _ in range(6)))
        assert [when for when in sent if when < right - 0.01] == pytest.approx(
            [0, 0, 0, 1] if right == 5 else [0, 0, 0], abs=0.3
        )
        assert now() == pytest.approx(right, abs=0.6)

    run(main)


def test_reset_that_moves_a_little():
    """The ends differ by less than a request takes. Then it is faster to wait for the later one than to ask."""

    async def main():
        server = FakeDiscord(5, 5)

        async def handler(url):
            await asyncio.sleep(0.05)
            reply = server.handle(url)
            if server.count('ok') % 5 == 2:
                change(reply.headers, reset=-0.03, after=-0.03)
            await asyncio.sleep(0.05)
            return reply

        http = client(handler)
        await http.request(send())
        await asyncio.gather(*(http.request(send()) for _ in range(29)))
        assert server.count('429') == 0, server.log
        assert [when for when, _, _ in server.log[5::5]] == pytest.approx(
            [when for when, _, _ in server.log[9::5]], abs=0.01
        )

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


def test_token_of_a_late_reply_is_free():
    """A request was counted in the last window, which its late reply shows. The token kept for it can be used at once."""

    async def main():
        server = FakeDiscord(5, 5)
        delays = iter([0.02, 2.0])

        async def handler(url):
            reply = server.handle(url)
            await asyncio.sleep(next(delays, 0.02))
            return reply

        http = client(handler)
        await http.request(send())
        await asyncio.sleep(4)
        slow = asyncio.create_task(http.request(send()))  # counted at 4 s, arrives at 6 s
        await asyncio.sleep(1.1)
        await asyncio.gather(slow, *(http.request(send()) for _ in range(5)))
        assert server.log[-1][0] == pytest.approx(6, abs=0.1)
        await http.request(send())
        assert now() > 10
        assert server.count('429') == 0, server.log

    run(main)


def test_token_of_a_late_reply_is_not_counted_twice():
    """The replies of this window already say that fewer tokens are left than we know of. Then none is free."""

    async def main():
        server = FakeDiscord(5, 5)
        delays = iter([0.02, 2.0, 1.0])

        async def handler(url):
            reply = server.handle(url)
            await asyncio.sleep(next(delays, 0.02))
            return reply

        http = client(handler)
        await http.request(send())
        await asyncio.sleep(4)
        slow = asyncio.create_task(http.request(send()))  # counted at 4 s, arrives at 6 s
        await asyncio.sleep(1.1)
        lost = asyncio.create_task(http.request(send()))  # Discord counts it in the new window
        await asyncio.sleep(0.1)
        lost.cancel()
        await http.request(send())  # "3 left": Discord has counted the lost one
        await slow
        await asyncio.gather(*(http.request(send()) for _ in range(5)))
        assert server.count('429') == 0, server.log

    run(main)


def test_late_reply_and_then_a_lost_one():
    """A 502 of the last window is retried in this one. Nobody knows whether Discord counted the retry, so no token is free."""

    async def main():
        server = FakeDiscord(3, 5)
        calls = 0

        async def handler(url):
            nonlocal calls
            calls += 1
            mine = calls
            reply = server.handle(url)
            if mine == 2:
                await asyncio.sleep(2)  # counted at 4 s, arrives at 6 s
                return FakeResponse(502, reply.headers, {})
            if mine == 4:
                raise OSError('connection lost')
            await asyncio.sleep(0.1 if mine > 4 else 0)
            return reply

        http = client(handler)
        await http.request(send())
        await asyncio.sleep(4)
        late = asyncio.create_task(outcome(http.request(send())))
        await asyncio.sleep(1.5)
        await http.request(send())  # opens the next window: 5.5 to 10.5 s
        assert await late == 'OSError'  # the retry was sent at 7 s
        await asyncio.gather(*(http.request(send()) for _ in range(2)))
        assert server.count('429') == 0, server.log

    run(main)


def test_late_reply_of_the_last_window_with_rounded_times():
    """This window seems to begin 1 ms before the last one ended. A late "0 left" of the last one is still late."""

    async def main():
        server = FakeDiscord(3, 5)
        calls = 0

        async def handler(url):
            nonlocal calls
            calls += 1
            mine = calls
            reply = server.handle(url)
            if mine == 3:
                await asyncio.sleep(2)  # counted at 4 s, arrives at 6 s
            elif mine == 4:
                change(reply.headers, reset=4.999 - now())
            await asyncio.sleep(0.1 if mine > 4 else 0)
            return reply

        http = client(handler)
        for _ in range(2):
            await http.request(send())
        await asyncio.sleep(4)
        late = asyncio.create_task(http.request(send()))
        await asyncio.sleep(5 - now())
        await asyncio.sleep(0)
        await http.request(send())  # opens the next window
        assert server.log[-1][0] < 5.02
        await late
        await asyncio.gather(*(http.request(send()) for _ in range(2)))
        assert [when for when, _, _ in server.log[4:]] == pytest.approx([6, 6], abs=0.05)  # nobody has to ask first
        assert server.count('429') == 0, server.log

    run(main)


def test_window_changes_while_the_body_is_read():
    """A 502 says "0 left". When its body arrives, that window is over and the next one is used up. Wait for the backoff."""

    async def main():
        server = FakeDiscord(2, 5)
        sent = []

        async def handler(url):
            sent.append(now())
            reply = server.handle(url)
            if len(sent) == 2:
                return FakeResponse(502, reply.headers, {}, body_delay=6)
            return reply

        http = client(handler)
        await http.request(send())
        late = asyncio.create_task(http.request(send()))  # the body arrives at 6 s
        await asyncio.sleep(5.5)
        await http.request(send())  # the next window: 5.5 to 10.5 s. The other token is kept for the retry.
        await late
        assert sent == pytest.approx([0, 0, 5.5, 7], abs=0.1)
        assert server.count('429') == 0, server.log

    run(main)


def test_next_window_begins_exactly_at_the_end():
    """Discord's next window begins in the millisecond in which the last one ends, before our timer. 4 of 5 are left."""

    async def main():
        sent = []
        replies = [(0.05, 5.0, 10.0), (0.2, 5.0, 5.0)]  # delay, Reset-After, Reset

        async def handler(url):
            sent.append(now())
            delay, after, end = replies.pop() if replies else (0.05, 4.0, 10.0)
            await asyncio.sleep(delay)
            reply = ok(5, 4 if len(sent) < 3 else 3, after)
            reply.headers['X-Ratelimit-Reset'] = f'{end:.3f}'
            return reply

        http = client(handler)
        http.get_ratelimit(f'{send().key}:1').limit = 5
        http.get_ratelimit(f'{send().key}:1').remaining = 5
        await http.request(send())  # the timer fires at 5.2 s
        lost = [asyncio.create_task(outcome(token(http.get_ratelimit('H:1')).acquire())) for _ in range(4)]
        await asyncio.gather(*lost)
        http.get_ratelimit('H:1').outgoing -= 4  # all 5 tokens of the first window are used
        http.get_ratelimit('H:1').remaining += 1
        await http.request(send())
        assert now() < 1
        await asyncio.gather(*(http.request(send()) for _ in range(3)))
        assert sent == pytest.approx([0, 0.2, 0.25, 0.25, 0.25], abs=0.01)

    run(main)


def delayed(server, delays, change_headers=lambda number, headers: None):
    """The first replies take ``delays`` seconds, later ones the last of these."""
    calls = 0

    async def handler(url):
        nonlocal calls
        calls += 1
        number = calls
        reply = server.handle(url)
        change_headers(number, reply.headers)
        await asyncio.sleep(delays[min(number, len(delays)) - 1])
        return reply

    return handler


def later(http, when, count=1):
    """Starts ``count`` requests at that time."""

    async def start():
        await asyncio.sleep(when - now())
        await asyncio.gather(*(http.request(send()) for _ in range(count)))

    return asyncio.create_task(start())


def times(server):
    return [when for when, _, _ in server.log]


def test_next_window_is_noticed_before_our_timer():
    """Discord's window ends at 5 s and our timer at 6 s, because the replies were slow. At 5.1 s, all tokens are free."""

    async def main():
        server = FakeDiscord(5, 5)
        http = client(delayed(server, [1, 1, 1, 1, 0.05]))
        await asyncio.gather(later(http, 0), later(http, 1.1, 3), later(http, 5.1), later(http, 5.2, 4))
        assert times(server) == pytest.approx([0, *[1.1] * 3, 5.1, *[5.2] * 4], abs=0.01)
        assert server.count('429') == 0, server.log

    run(main)


def test_wrong_end_is_forgotten_in_the_next_window():
    """In the first window, the replies name different ends. After the second one, all 5 are sent at once again."""

    async def main():
        server = FakeDiscord(5, 5)
        http = client(
            delayed(server, [1, 1, 0.05], lambda number, headers: change(headers, *(3, 3) if number == 2 else (0, 0)))
        )
        await asyncio.gather(later(http, 0), later(http, 1.1), later(http, 5.1), later(http, 11, 5))
        assert times(server) == pytest.approx([0, 1.1, 5.1, *[11] * 5], abs=0.01)
        assert server.count('429') == 0, server.log

    run(main)


def test_late_reply_after_the_next_window_was_noticed():
    """The next window was noticed before our timer. A late reply of the last one must not end it."""

    async def main():
        server = FakeDiscord(5, 5)
        http = client(delayed(server, [1, 0.9, 0.05]))
        # Counted at 4.8 s, arrives at 5.7 s
        await asyncio.gather(later(http, 0), later(http, 4.8), later(http, 5.1), later(http, 5.8, 9))
        assert server.count('429') == 0, server.log
        assert times(server)[3:7] == pytest.approx([5.8] * 4, abs=0.01)

    run(main)


def test_token_of_a_late_reply_before_our_timer():
    """The next window was noticed before our timer. A late reply of the last one gives a token back."""

    async def main():
        server = FakeDiscord(5, 5)
        http = client(delayed(server, [1, 1, 1, 1.4, 0.05]))
        # The fourth is counted at 4 s and arrives at 5.4 s
        await asyncio.gather(later(http, 0), later(http, 1.1, 2), later(http, 4), later(http, 5.1), later(http, 5.5, 4))
        assert times(server) == pytest.approx([0, 1.1, 1.1, 4, 5.1, *[5.5] * 4], abs=0.01)
        assert server.count('429') == 0, server.log

    run(main)


def test_token_of_a_late_reply_before_the_first_reply_of_the_window():
    """Our timer has fired, and no reply has come since. The late reply still gives a token back."""

    async def main():
        server = FakeDiscord(5, 5)
        http = client(delayed(server, [0.02, 2, 0.02, 0.02, 0.02, 2]))
        # The second is counted at 4 s and arrives at 6 s
        await asyncio.gather(later(http, 0), later(http, 4), later(http, 4.1, 3), later(http, 5.1, 3), later(http, 6.1, 2))
        assert times(server)[5:] == pytest.approx([5.1] * 3 + [6.1] * 2, abs=0.01)
        assert server.count('429') == 0, server.log

    run(main)


def test_sent_before_our_timer_and_counted_in_the_next_window():
    """The first reply of a window was sent before our timer fired, and its rounded times seem to begin too early."""

    async def main():
        server = FakeDiscord(5, 5)

        async def handler(url):
            await asyncio.sleep(0.01)
            reply = server.handle(url)
            if len(server.log) == 2:
                change(reply.headers, reset=-0.002)
            await asyncio.sleep(0.05 if len(server.log) != 2 else 0.1)
            return reply

        http = client(handler)
        # Discord's window ends at 5.01 s and our timer fires at 5.07 s
        await asyncio.gather(later(http, 0), later(http, 5.001), later(http, 5.2, 9))
        assert server.count('429') == 0, server.log
        assert times(server)[2:6] == pytest.approx([5.21] * 4, abs=0.01)

    run(main)


def test_replies_without_times():
    """Only the first reply says when the window ends. The others don't change that."""

    async def main():
        server = FakeDiscord(5, 5)

        def remove(number, headers):
            if number in (2, 3, 4, 5):
                del headers['X-Ratelimit-Reset'], headers['X-Ratelimit-Reset-After']

        http = client(delayed(server, [0.02], remove))
        for _ in range(5):
            await http.request(send())
            await asyncio.sleep(0.01)
        await asyncio.gather(*(http.request(send()) for _ in range(5)))
        assert server.count('429') == 0, server.log

    run(main)


def test_slow_reply_after_one_without_times():
    """One reply of the window has no Reset header. The window is still the known one, and a slow reply delays nobody."""

    async def main():
        server = FakeDiscord(3, 5)
        http = client(
            delayed(server, [0, 0.1, 3, 0], lambda number, headers: number == 2 and headers.pop('X-Ratelimit-Reset'))
        )
        await asyncio.gather(later(http, 0), later(http, 0.1, 2), later(http, 4))
        assert times(server) == pytest.approx([0, 0.1, 0.1, 5], abs=0.15)
        assert server.count('429') == 0, server.log

    run(main)


def test_window_without_times():
    """The first reply of a window has no Reset header. A late reply of the last window must not end this one."""

    async def main():
        server = FakeDiscord(3, 5)
        http = client(
            delayed(server, [0, 0, 2, 0], lambda number, headers: number == 4 and headers.pop('X-Ratelimit-Reset'))
        )
        # The third is counted at 4 s and arrives at 6 s
        await asyncio.gather(later(http, 0, 2), later(http, 4), later(http, 5.5), later(http, 6.5, 3))
        assert server.count('429') == 0, server.log

    run(main)


@pytest.mark.parametrize('tick', [0, 1 / 64], ids=['exact clock', 'coarse clock'])
def test_no_reset_header_and_a_wrong_reset_after(tick):
    """Discord's clock is never named, and one reply has an absurd time. The next request was answered later: it is right."""

    async def main():
        server = FakeDiscord(5, 5)

        def remove(number, headers):
            del headers['X-Ratelimit-Reset']
            if number == 2:
                headers['X-Ratelimit-Reset-After'] = str(YEARS)

        http = client(delayed(server, [0.02], remove))
        for _ in range(12):
            await http.request(send())
        assert now() < 11
        assert server.count('429') == 0, server.log

    run(main, tick=tick)


def test_route_moves_to_a_bucket_that_has_tokens():
    """3 of 5 tokens are used when the route gets another bucket. That one has all of its tokens."""

    async def main():
        server = FakeDiscord(5, 5)
        server.bucket_of = lambda url: ('AB'[now() > 0.5],) * 2  # type: ignore
        http = client(delayed(server, [0.02]))
        await asyncio.gather(later(http, 0, 3), later(http, 1), later(http, 1.1, 4))
        assert times(server)[3:] == pytest.approx([1, *[1.1] * 4], abs=0.01)
        assert server.count('429') == 0, server.log

    run(main)


# -- one wrong reply --------------------------------------------------------------------------------------------------


def change(headers, reset=0.0, after=0.0):
    headers['X-Ratelimit-Reset'] = str(float(headers['X-Ratelimit-Reset']) + reset)
    headers['X-Ratelimit-Reset-After'] = str(float(headers['X-Ratelimit-Reset-After']) + after)


YEARS = 1e8
WRONG = {
    'reset too late': {'reset': YEARS},
    'reset 3 s too late': {'reset': 3},
    'reset too early': {'reset': -YEARS},
    'reset after too late': {'after': YEARS},
    'both too late': {'reset': YEARS, 'after': YEARS},
    'both 3 s too late': {'reset': 3, 'after': 3},
    'reset infinite': {'reset': math.inf},
    'reset nan': {'reset': math.nan},
    'reset after infinite': {'after': math.inf},
    'reset after nan': {'after': math.nan},
    'both infinite': {'reset': math.inf, 'after': math.inf},
    'reset nan, reset after too late': {'reset': math.nan, 'after': YEARS},
}


@pytest.mark.parametrize('number', [1, 3])
@pytest.mark.parametrize('wrong', WRONG.values(), ids=WRONG)
@pytest.mark.parametrize('tick', [0, 1 / 64], ids=['exact clock', 'coarse clock'])
def test_one_wrong_reply(wrong, number, tick):
    """One reply names wrong times. Later ones are right, so nothing changes: 5 requests every 5 s and no 429."""

    async def main():
        server = FakeDiscord(5, 5)

        async def handler(url):
            await asyncio.sleep(0.01)
            reply = server.handle(url)
            if server.count('ok') == number:
                change(reply.headers, **wrong)
            await asyncio.sleep(0.01)
            return reply

        http = client(handler)
        for _ in range(4):  # one after the other
            await http.request(send())
        await asyncio.gather(*(http.request(send()) for _ in range(26)))
        assert now() < 26
        assert server.count('429') == 0, server.log

    run(main, tick=tick)


def test_late_reply_and_another_program():
    """In the new window, 2 requests of another program and 3 of ours use the bucket up. The late reply frees no token."""

    async def main():
        server = FakeDiscord(5, 5)
        delays = iter([0.0, 2.0, 0.0])

        async def handler(url):
            reply = server.handle(url)
            await asyncio.sleep(next(delays, 1.0))
            return reply

        http = client(handler)

        async def at(when):
            await asyncio.sleep(when)
            await http.request(send())

        calls = [asyncio.ensure_future(at(when)) for when in (0, 4, 5.1, 5.2, 5.2, 5.3)]
        await asyncio.sleep(5.05)
        for _ in range(2):  # the other program
            server.take(server.bucket_of('POST /channels/1/messages')[1])
        await asyncio.gather(*calls)
        assert server.count('ok') == 6
        assert server.count('429') == 0, server.log

    run(main)


@pytest.mark.parametrize('wrong', WRONG.values(), ids=WRONG)
def test_one_wrong_reply_in_a_burst(wrong):
    """The same, but the wrong reply is the first of 5 that are on their way together. At most that window gets 429s."""

    async def main():
        server = FakeDiscord(5, 5)

        async def handler(url):
            await asyncio.sleep(0.01)
            reply = server.handle(url)
            if server.count('ok') == 6:
                change(reply.headers, **wrong)
            await asyncio.sleep(0.01 * (1 + server.count('ok') % 5))
            return reply

        http = client(handler)
        await http.request(send())
        await asyncio.sleep(6)
        await asyncio.gather(*(http.request(send()) for _ in range(30)))
        assert now() < 38
        assert sum(when > 12 for when, _, what in server.log if what == '429') == 0, server.log

    run(main)


def test_hash_that_changes_with_every_reply():
    """The hash says nothing here, but the times do: it is one bucket, and its tokens must not be forgotten."""

    async def main():
        server = FakeDiscord(5, 5)
        server.bucket_of = lambda url: ('AB'[len(server.log) % 2], url)  # type: ignore

        async def handler(url):
            reply = server.handle(url)
            await asyncio.sleep(0.03 * (1 + len(server.log) % 3))
            return reply

        http = client(handler)
        await asyncio.gather(*(http.request(send()) for _ in range(30)))
        assert server.count('429') == 0, server.log

    run(main)


# -- the queue and the table ------------------------------------------------------------------------------------------


def test_waiter_behind_a_cancelled_one():
    """Two waiters gave up. That doesn't use up the tokens of the next window."""

    async def main():
        server = FakeDiscord(2, 5)

        async def handler(url):
            return server.handle(url)

        http = client(handler)
        tasks = [asyncio.create_task(outcome(http.request(send()))) for _ in range(6)]
        await asyncio.sleep(1)
        for task in tasks[2:4]:
            task.cancel()
        await asyncio.gather(*tasks)
        assert now() < 6

    run(main)


@pytest.mark.parametrize('what', ['on its way', 'waiting'])
def test_bucket_in_use_stays_in_the_table(what):
    """A request needs more than 300 s, or many wait and the window has just ended. The bucket must not be removed."""

    async def main():
        server = FakeDiscord(1, 600)

        async def handler(url):
            if what == 'on its way' and server.log:
                await asyncio.sleep(400)
            return server.handle(url)

        http = client(handler)
        await http.request(send())
        bucket = http._buckets['H:1']
        await asyncio.sleep(601 if what == 'on its way' else 1)
        tasks = [asyncio.create_task(http.request(send())) for _ in range(1 if what == 'on its way' else 3)]
        await asyncio.sleep(350)
        if what == 'waiting':
            bucket.reset()  # as the timer does. Nobody whom it woke has run yet.
        for channel in range(260):
            http.get_ratelimit(f'other:{channel}')
        assert http._buckets['H:1'] is bucket
        for task in tasks:
            task.cancel()

    run(main)


def test_request_without_headers_keeps_its_token():
    """The window is over and no reply of the next one is there yet. A lost request may count, so its token isn't free."""

    async def main():
        server = FakeDiscord(5, 5)
        calls = 0

        async def handler(url):
            nonlocal calls
            calls += 1
            mine = calls
            reply = server.handle(url)
            if mine == 2:
                await asyncio.sleep(0.1)
                raise OSError('connection lost')
            await asyncio.sleep(1 if mine > 2 else 0)
            return reply

        http = client(handler)
        await http.request(send())
        await asyncio.sleep(6)
        tasks = [asyncio.create_task(outcome(http.request(send()))) for _ in range(4)]
        await asyncio.sleep(0.5)
        tasks += [asyncio.create_task(outcome(http.request(send()))) for _ in range(2)]
        await asyncio.sleep(0.4)
        assert calls == 6  # 5 in the new window, and one waits
        await asyncio.gather(*tasks)

    run(main)


def test_lowest_number_counts():
    """Another program shares the window. The reply that says "0 left" overtakes the one that says "2 left"."""

    async def main():
        server = FakeDiscord(3, 5)
        delays = iter([0.0, 8.0, 1.0, 0.1, 0.0])

        async def handler(url):
            reply, delay = server.handle(url), next(delays)
            await asyncio.sleep(delay)
            return reply

        http = client(handler)
        await http.request(send())
        slow = asyncio.create_task(http.request(send()))  # its reply is about the first window, and arrives at 8 s
        await asyncio.sleep(5.5)
        first = asyncio.create_task(http.request(send()))
        await asyncio.sleep(0.1)
        server.handle('POST /channels/1/messages')  # the other program
        await http.request(send())
        await asyncio.gather(first, slow)
        await http.request(send())
        assert server.count('429') == 0, server.log

    run(main)


def test_cancelled_after_a_502():
    """Two requests reach Discord in the next window. It counts the first one, which gets a 502 and is cancelled, and the
    other one is slow. So only 3 of 5 tokens are left."""

    async def main():
        server = FakeDiscord(5, 5)
        delays = iter([0.0, 0.2, 3.0])

        async def handler(url):
            delay = next(delays, 0.0)
            await asyncio.sleep(delay)
            reply = server.handle(url)
            return FakeResponse(502, reply.headers, {}) if delay == 0.2 else reply

        http = client(handler)
        await http.request(send())
        await asyncio.sleep(4.9)
        broken, slow = (asyncio.create_task(http.request(send())) for _ in range(2))
        await asyncio.sleep(0.5)
        broken.cancel()
        await asyncio.gather(slow, *(http.request(send()) for _ in range(4)))
        assert server.count('429') == 0, server.log

    run(main)


def test_cancelled_after_a_late_502():
    """A 502 is about the last window, so its token is free in this one, also if the request is cancelled before its retry."""

    async def main():
        server = FakeDiscord(2, 5)
        delays = iter([0.0, 6.0, 0.0, 0.0])

        async def handler(url):
            reply, delay = server.handle(url), next(delays)
            await asyncio.sleep(delay)
            return FakeResponse(502, reply.headers, {}) if delay else reply

        http = client(handler)
        await http.request(send())
        slow = asyncio.create_task(http.request(send()))
        await asyncio.sleep(5.5)
        await http.request(send())
        await asyncio.sleep(1)
        slow.cancel()
        await http.request(send())
        assert now() < 7
        assert server.count('429') == 0, server.log

    run(main)


def test_reset_header_is_text():
    async def main():
        async def handler(url):
            return FakeResponse(200, {**bucket_headers(5, 4, 1), 'X-Ratelimit-Reset': 'soon'}, {'ok': True})

        assert await outcome(client(handler).request(send())) == 'ok'

    run(main)


def answers(server):
    async def handler(url):
        return server.handle(url)

    return handler


def test_bucket_that_was_used_lately_stays():
    """Only a bucket that nobody has used for 5 minutes can be removed: it still knows the limit."""

    async def main():
        http = client(answers(FakeDiscord(5, 5)))
        await http.request(send())
        await asyncio.sleep(400)
        assert http._buckets['H:1'].is_inactive()
        await http.request(send())
        await asyncio.sleep(200)
        assert not http._buckets['H:1'].is_inactive()

    run(main)
