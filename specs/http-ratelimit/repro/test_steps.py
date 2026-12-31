"""Buckets that count by steps. One request is free after each step, and every request moves the end by one step.

See https://github.com/zacker150/discord.py/pull/235 for the measurements.
"""

from __future__ import annotations

import asyncio
import collections
from typing import List

import pytest

from harness import FakeDiscord, FakeResponse, bucket_headers, client, ok, run, send, token, too_many
from test_repro import now, outcome
from test_shared import PINS, SEND, route


def accepted(server: FakeDiscord) -> List[float]:
    return [when for when, _, what in server.log if what == 'ok']


def delayed(server, delay=0.05, delays=()):
    """The n-th reply takes ``delays[n]`` seconds, and all others ``delay``."""
    rest = iter(delays)

    async def handler(url):
        reply = server.handle(url)
        await asyncio.sleep(next(rest, delay))
        return reply

    return handler


async def learn(http):
    """The limiter finds out that the bucket has steps, and then all requests are free again."""
    await http.request(send())
    await asyncio.sleep(200)
    await asyncio.gather(http.request(send()), http.request(send()))
    await asyncio.sleep(200)


@pytest.mark.parametrize('steps', [False, True], ids=['window', 'steps'])
def test_six_messages_from_six_programs(steps):
    """Measured: Discord refuses the sixth with `retry_after` 0.917, while all requests are free after 4.917 s."""

    async def main():
        server = FakeDiscord(5, 5, steps=steps)
        replies = []

        async def handler(url):
            reply = server.handle(url)
            replies.append((reply.status, reply.headers['X-Ratelimit-Remaining'], reply.headers['X-Ratelimit-Reset-After']))
            if reply.status == 429:
                assert reply._body['retry_after'] == pytest.approx(0.917 if steps else 4.917)
            return reply

        async def program(delay):
            await asyncio.sleep(delay)
            await client(handler).request(send())

        await asyncio.gather(*map(program, [0, 0, 0, 0, 0, 0.083]))
        ends = ['1.000', '2.000', '3.000', '4.000', '5.000'] if steps else ['5.000'] * 5
        assert replies[:6] == [*((200, str(4 - i), end) for i, end in enumerate(ends)), (429, '0', '4.917')]
        assert [when for when, _, _ in server.log[5:]] == pytest.approx([0.083, 1 if steps else 5], abs=0.02)

    run(main)


@pytest.mark.parametrize('steps', [False, True], ids=['window', 'steps'])
def test_twelve_messages_at_once(steps):
    """One request finds the bucket. Then as many go as are free, and each other one as soon as Discord accepts it."""

    async def main():
        server = FakeDiscord(5, 5, steps=steps)
        http = client(delayed(server))
        await asyncio.gather(*(http.request(send()) for _ in range(12)))
        expected = [0, 0, 0, 0, 0, 1, 2, 3, 4, 5, 6, 7] if steps else [0] * 5 + [5] * 5 + [10] * 2
        assert accepted(server) == pytest.approx(expected, abs=0.2)
        assert server.count('429') == 0, server.log

    run(main)


@pytest.mark.parametrize('steps', [False, True], ids=['window', 'steps'])
@pytest.mark.parametrize('delays', [[0.1, 1.9, 0.1, 0.7, 0.3], [0.1, 0.1, 0.4, 0.9, 1.6]], ids=['mixed', 'in order'])
def test_replies_that_overtake_each_other(steps, delays):
    """`Remaining` and `Reset` arrive in a mixed order. No request is sent before Discord accepts it."""

    async def main():
        server = FakeDiscord(5, 5, steps=steps)
        http = client(delayed(server, 0.1, delays * 4))
        await asyncio.gather(*(http.request(send()) for _ in range(20)))
        assert server.count('429') == 0, server.log
        assert now() < (18 if steps else 18.5)

    run(main)


def test_latest_end_counts():
    """The replies name ends that are far apart. All of them are right, and the window ends at the last one."""

    async def main():
        server = FakeDiscord(5, 5, steps=True)
        http = client(delayed(server, 0.05, [0.05, 0.4, 0.3, 0.2, 0.1]))
        await asyncio.gather(*(http.request(send()) for _ in range(5)))
        bucket = http._buckets['H:1']
        assert bucket.expires == pytest.approx(5, abs=0.2)
        assert not bucket._is_unsure
        assert bucket._step == pytest.approx(1, abs=0.1)

    run(main)


def test_reply_that_shows_the_steps():
    """Its headers show that requests are free since then, so one that waits goes at once. The body takes longer."""

    async def main():
        server = FakeDiscord(5, 5, steps=True)
        http = client(delayed(server))
        await http.request(send())
        await asyncio.sleep(50)
        start = now()
        for _ in range(4):
            server.handle('POST /channels/1/messages')  # another program

        delays = iter([(0, 0.05, 0), (2, 1.5, 5)])  # until Discord has it, until the headers arrive, until the body does

        async def handler(url):
            there, back, body = next(delays, (0, 0.05, 0))
            await asyncio.sleep(there)
            reply = server.handle(url)
            reply._body_delay = body
            await asyncio.sleep(back)
            return reply

        http._HTTPClient__session.handler = handler  # type: ignore
        first, second = (asyncio.create_task(http.request(send())) for _ in range(2))
        await asyncio.sleep(3)
        await http.request(send())
        assert accepted(server)[-1] - start == pytest.approx(3.5, abs=0.05)
        await asyncio.gather(first, second)

    run(main)


def test_step_is_never_too_long():
    """The step that the limiter knows comes from rounded times. It is at most a bit short, so requests wait a bit longer."""

    async def main():
        server = FakeDiscord(6, 5, steps=True)  # GET pins: 0.833 s
        http = client(delayed(server))
        await asyncio.gather(*(http.request(send()) for _ in range(40)))
        assert server.count('429') == 0, server.log
        assert now() < 34 * 5 / 6 + 0.5

    run(main)


def test_step_gets_more_exact():
    """Two requests in a bucket that wasn't quite free show a step of 0.7 s. The next reply knows better: it is 1 s."""

    async def main():
        server = FakeDiscord(5, 5, steps=True)
        http = client(delayed(server))
        await http.request(send())
        await asyncio.sleep(50)
        full(server, 4.9)
        await asyncio.gather(http.request(send()), http.request(send()))
        assert http._buckets['H:1']._step == pytest.approx(0.7, abs=0.02)
        await asyncio.sleep(50)
        start = now()
        await asyncio.gather(*(http.request(send()) for _ in range(6)))
        assert now() - start == pytest.approx(1, abs=0.2)
        assert server.count('429') == 0, server.log

    run(main)


def test_step_in_rounded_times():
    """The ends are 1.0009 s apart, but the times in the headers are cut off to milliseconds."""

    async def main():
        def reply(left, reset, reset_after):
            times = {'X-Ratelimit-Reset': reset, 'X-Ratelimit-Reset-After': reset_after}
            return FakeResponse(200, {**bucket_headers(5, left, 0), **times}, {})

        replies = [reply(4, '101.000', '1.001'), reply(4, '201.001', '1.001'), reply(3, '202.001', '2.001')]

        async def handler(url):
            answer = replies.pop(0)
            await asyncio.sleep(0.05)
            return answer

        http = client(handler)
        await http.request(send())
        await asyncio.sleep(50)
        await asyncio.gather(http.request(send()), http.request(send()))
        assert http._buckets['H:1']._step == pytest.approx(1.001, abs=0.001)

    run(main)


def test_nothing_is_used():
    """A reply says that all requests are free, although it needed one itself. There is no step to learn."""

    async def main():
        http = client(limits(ok(5, 5, 3), ok(5, 5, 3), ok(5, 4, 3))[0])
        for _ in range(3):
            await http.request(send())
        assert http._buckets['H:1']._step == 0

    run(main)


def test_requests_on_their_way_use_steps_too():
    """Five replies are slow. The requests that wait don't take the steps that these five use."""

    async def main():
        server = FakeDiscord(5, 5, steps=True)
        http = client(delayed(server))
        await learn(http)
        http._HTTPClient__session.handler = delayed(server, 0.05, [3] * 5)  # type: ignore
        start = now()
        await asyncio.gather(*(http.request(send()) for _ in range(8)))
        assert server.count('429') == 0, server.log
        assert now() - start < 6

    run(main)


def test_lost_request_frees_its_step():
    """One of five requests never reaches Discord. The one that waits goes at once, not after the step."""

    async def main():
        server = FakeDiscord(5, 5, steps=True)
        http = client(delayed(server))
        await learn(http)
        lost = iter([True])

        async def handler(url):
            if next(lost, False):
                await asyncio.sleep(0.4)
                raise OSError('lost')
            return server.handle(url)

        http._HTTPClient__session.handler = handler  # type: ignore
        start = now()
        results = await asyncio.gather(*(outcome(http.request(send())) for _ in range(6)))
        assert results == ['OSError'] + ['ok'] * 5
        assert now() - start == pytest.approx(0.4, abs=0.05)
        assert server.count('429') == 0, server.log

    run(main)


def test_error_after_the_steps_are_over():
    """The client knows the steps, and all requests are free. Then a request fails without a reply."""

    async def main():
        server = FakeDiscord(5, 5, steps=True)
        http = client(delayed(server))
        await learn(http)

        async def broken(url):
            raise OSError('connection lost')

        http._HTTPClient__session.handler = broken  # type: ignore
        assert await outcome(http.request(send())) == 'OSError'

    run(main)


def test_slow_requests():
    """Discord counts a request when it arrives, up to 1 s after it was sent. The limiter waits for the reply."""

    async def main():
        server = FakeDiscord(5, 5, steps=True)
        delays = iter([0.0, 0.0, 0.0, 0.0, 1.0, 0.7, 0.9, 0.2] * 4)

        async def handler(url):
            await asyncio.sleep(next(delays))
            return server.handle(url)

        http = client(handler)
        await asyncio.gather(*(http.request(send()) for _ in range(24)))
        assert server.count('429') == 0, server.log

    run(main)


def test_window_is_no_step():
    """All tokens of a fixed window are used at once, and nothing is sent before it ends, even after a 429."""

    async def main():
        server = FakeDiscord(5, 5)
        server.buckets['POST /channels/1/messages'] = (3, 5.0)  # another program
        http = client(delayed(server))
        await asyncio.gather(*(http.request(send()) for _ in range(6)))
        assert http._buckets['H:1']._step == 0
        assert server.count('429') <= 1, server.log
        assert accepted(server)[2] == pytest.approx(5, abs=0.1)

    run(main)


def test_times_of_a_429_that_differ_a_bit():
    """The body of a 429 names 4.8 s, and its header 5 s. A step of 0.05 s would explain that, but it is a window."""

    async def main():
        handler, sent = limits(too_many(4.8, bucket_headers(5, 0, 5)), *(ok(5, left, 5) for left in (4, 3, 2, 1, 0)))
        http = client(handler)
        tasks = [asyncio.create_task(http.request(send())) for _ in range(5)]
        await asyncio.sleep(1)
        assert http._buckets['H:1']._step == 0
        await asyncio.gather(*tasks)
        assert http._buckets['H:1']._step == 0
        assert sent == pytest.approx([0, *[5] * 5], abs=0.05)

    run(main)


def test_bucket_that_changes_its_kind():
    """The steps are gone. Two replies that name the same end show it."""

    async def main():
        server = FakeDiscord(5, 5, steps=True)
        http = client(delayed(server))
        await learn(http)
        assert http._buckets['H:1']._step > 0
        server.steps = False
        server.buckets.clear()
        start = now()
        await asyncio.gather(*(http.request(send()) for _ in range(5)))
        assert http._buckets['H:1']._step == 0
        await http.request(send())
        assert now() - start == pytest.approx(5, abs=0.2)
        assert server.count('429') == 0, server.log

    run(main)


def test_two_replies_show_that_the_steps_are_gone():
    """The first one could still be about steps: 5 requests are used, for 5 s. The second one names the same end for 4."""

    async def main():
        server = FakeDiscord(5, 5, steps=True)
        http = client(delayed(server))
        await learn(http)
        server.steps = False
        server.buckets['POST /channels/1/messages'] = (3, now() + 5)  # another program
        http._HTTPClient__session.handler = delayed(server, 0.05, [0.2])  # type: ignore
        start = now()
        await asyncio.gather(*(http.request(send()) for _ in range(2)))
        await http.request(send())
        assert now() - start == pytest.approx(5, abs=0.2)
        assert server.count('429') == 0, server.log

    run(main)


def full(server, seconds=0.0):
    """Another program has used all requests of channel 1, and ``seconds`` have passed since then."""
    server.buckets['POST /channels/1/messages'] = (0, now() + server.window - seconds)


def test_refused_request_goes_alone():
    """Another program has used the bucket. One request goes at the next step. The others wait until all are free."""

    async def main():
        server = FakeDiscord(5, 5, steps=True)
        http = client(delayed(server, 0))
        full(server)
        await asyncio.gather(*(http.request(send()) for _ in range(4)))
        assert server.count('429') == 1, server.log
        assert accepted(server) == pytest.approx([1, 6, 6, 6], abs=0.05)
        await asyncio.sleep(50)
        start = now()
        full(server)
        await http.request(send())  # it works more than once
        assert now() - start == pytest.approx(1, abs=0.05)

    run(main)


def test_two_refused_requests():
    """Both are refused before the client knows the bucket. One goes at the next step, and the other one doesn't race it."""

    async def main():
        server = FakeDiscord(5, 5, steps=True)
        http = client(delayed(server, 0.05))
        await learn(http)
        start = now()
        full(server)
        await asyncio.gather(*(http.request(send()) for _ in range(2)))
        assert [round(when - start) for when, _, what in server.log if when >= start and what == '429'] == [0, 0]
        assert [when - start for when in accepted(server) if when >= start] == pytest.approx([1, 6], abs=0.1)

    run(main)


def test_refused_twice():
    """Another program takes every step. After the second 429 the request waits until all are free, so it uses few tries."""

    async def main():
        server = FakeDiscord(5, 5, steps=True)
        full(server)

        async def other():
            for _ in range(3):
                await asyncio.sleep(1)
                server.handle('POST /channels/1/messages')

        asyncio.create_task(other())
        await asyncio.sleep(0)
        await client(delayed(server, 0)).request(send())
        ours = [when for when, _, what in server.log if what == '429']
        assert ours == pytest.approx([0, 1], abs=0.02)
        assert now() == pytest.approx(6, abs=0.02)  # what the second 429 named

    run(main)


def test_steps_again_after_a_window_without_429():
    """Nobody else uses the bucket any more. From the second window on, requests go as soon as they are free."""

    async def main():
        server = FakeDiscord(5, 5, steps=True)
        http = client(delayed(server))
        full(server)
        await http.request(send())
        await asyncio.sleep(50)
        await learn(http)
        start = now()
        await asyncio.gather(*(http.request(send()) for _ in range(9)))
        assert now() - start == pytest.approx(4, abs=0.2)
        assert server.count('429') == 1, server.log

    run(main)


def test_shortest_retry_after():
    """Discord names at least 0.3 s, even if one request is free earlier."""

    async def main():
        server = FakeDiscord(1, 0.25, steps=True)  # reactions
        full(server, 0.1)
        await client(delayed(server, 0)).request(send())
        assert [when for when, _, _ in server.log] == pytest.approx([0, 0.3], abs=0.02)

    run(main)


def test_shortest_retry_after_of_short_steps():
    """One request is free after 0.05 s, and Discord says 0.3 s. That is still before all of them are free."""

    async def main():
        server = FakeDiscord(5, 1.25, steps=True)
        http = client(delayed(server, 0))
        full(server, 0.2)
        await asyncio.gather(*(http.request(send()) for _ in range(3)))
        assert accepted(server) == pytest.approx([0.3, 1.3, 1.3], abs=0.05)
        assert 0 < http._buckets['H:1']._step <= 0.25

    run(main)


def test_rounded_retry_after():
    """6 requests per 5 s: a step lasts 0.8333 s, and Discord rounds that up."""

    async def main():
        handler, sent = limits(too_many(0.834, bucket_headers(6, 0, 5)))
        await client(handler).request(send())
        assert sent == pytest.approx([0, 0.834], abs=0.01)

    run(main)


def test_wrong_proof_of_steps():
    """The times of a 429 near the end of a fixed window are wrong, and seem to prove short steps. The next reply shows that
    a step can't be that short. The client forgets it, and uses all tokens at once."""

    async def main():
        server = FakeDiscord(5, 5)
        wrong = iter([True])

        async def handler(url):
            await asyncio.sleep(0.05)
            reply = too_many(0.3, bucket_headers(5, 0, 0.35)) if next(wrong, False) else server.handle(url)
            await asyncio.sleep(0.05)
            return reply

        http = client(handler)
        await asyncio.gather(*(http.request(send()) for _ in range(5)))
        assert now() < 1
        assert server.count('429') == 0, server.log

    run(main)


def test_window_that_ends_in_less_than_a_step():
    """A 429 near the end of a fixed window. `retry_after` is 0.3 s, but all are free after 0.302 s. That is no step."""

    async def main():
        handler, _ = limits(too_many(0.3, bucket_headers(5, 0, 0.302)))
        http = client(handler)
        request = asyncio.create_task(http.request(send()))
        await asyncio.sleep(0.1)
        assert http._buckets['H:1']._step == 0
        await request

    run(main)


def test_maximum_after_a_429():
    """Another program has used 3 requests per 60 s, and the maximum is 30 s. One request can go after 20 s. The other one
    would have to wait for longer than 30 s, so it raises at once, and doesn't wait until the first one has gone."""

    async def main():
        server = FakeDiscord(3, 60, steps=True)
        http = client(delayed(server), max_ratelimit_timeout=30)
        full(server)
        first = asyncio.create_task(http.request(send()))
        await asyncio.sleep(1)
        assert await outcome(http.request(send())) == 'RateLimited'
        assert now() == pytest.approx(1, abs=0.01)
        await first
        assert accepted(server) == pytest.approx([20], abs=0.2)

    run(main)


def test_maximum_and_two_refused_requests():
    """The same, but Discord refuses both. Only one can use the next step."""

    async def main():
        server = FakeDiscord(3, 60, steps=True)
        http = client(delayed(server), max_ratelimit_timeout=30)
        await learn(http)
        start = now()
        full(server)
        results = await asyncio.gather(*(outcome(http.request(send())) for _ in range(2)))
        assert sorted(results) == ['RateLimited', 'ok']
        assert now() - start == pytest.approx(20, abs=0.3)

    run(main)


def test_maximum_after_a_refused_request_has_gone():
    """A request waits for the next token. Then a refused one takes it, because Discord told it to go at this time. The next
    token after that is over 30 s away, so the first one raises right then."""

    async def main():
        server = FakeDiscord(3, 90, steps=True)
        delays = iter([(0, 0, 70), (75, 16, 100)])  # until Discord has it, until the headers arrive, until the body does

        async def handler(url):
            there, back, body = next(delays, (0, 0, 0))
            await asyncio.sleep(there)
            reply = server.handle(url)
            reply._body_delay = body
            await asyncio.sleep(back)
            return reply

        http = client(delayed(server), max_ratelimit_timeout=30)
        await learn(http)
        await asyncio.sleep(200)
        http._HTTPClient__session.handler = handler  # type: ignore
        start = now()
        full(server)
        refused, slow = (asyncio.create_task(http.request(send())) for _ in range(2))
        await asyncio.sleep(92)
        assert await outcome(http.request(send())) == 'RateLimited'
        assert now() - start == pytest.approx(100, abs=0.1)
        await asyncio.gather(refused, slow)

    run(main)


def test_maximum_after_a_merge():
    """The same, but meanwhile the limiter of the refused request was merged into the one where the other request waits."""

    async def main():
        http = client(lambda url: None, max_ratelimit_timeout=30)  # type: ignore
        old, new = http.get_ratelimit('old'), http.get_ratelimit('new')
        refused, slow, waits = token(old), token(new), token(new)
        await refused.acquire()
        await slow.acquire()
        new.limit, new._step, new.expires = 3, 30, now() + 55
        retry = asyncio.create_task(refused.acquire_again(10, has_steps=True))
        waiting = asyncio.create_task(outcome(waits.acquire()))
        await asyncio.sleep(1)
        old.merge_into(new)
        assert await waiting == 'RateLimited'
        assert now() == pytest.approx(10, abs=0.01)
        await retry
        assert new.outgoing == 2

    run(main)


def test_maximum_is_about_one_request():
    """All requests are free after 60 s, but one is free after 30 s. A maximum of 40 s allows that."""

    async def main():
        server = FakeDiscord(2, 60, steps=True)  # replace all server commands
        http = client(delayed(server), max_ratelimit_timeout=40)
        await http.request(send())
        await asyncio.sleep(200)
        start = now()
        results = await asyncio.gather(*(outcome(http.request(send())) for _ in range(2)))
        assert results == ['ok', 'ok']
        await http.request(send())
        assert now() - start == pytest.approx(30, abs=0.2)
        full(server)
        results = await asyncio.gather(
            *(outcome(client(delayed(server), max_ratelimit_timeout=40).request(send())) for _ in '1')
        )
        assert results == ['ok']
        assert now() - start == pytest.approx(60, abs=0.3)

    run(main)


def test_maximum_with_a_long_queue():
    """One request is free after 40 s, and the maximum is 30 s. Whoever finds no token raises at once."""

    async def main():
        server = FakeDiscord(2, 80, steps=True)
        http = client(delayed(server), max_ratelimit_timeout=30)
        await http.request(send())
        await asyncio.sleep(200)
        start = now()
        results = await asyncio.gather(*(outcome(http.request(send())) for _ in range(4)))
        assert collections.Counter(results) == {'ok': 2, 'RateLimited': 2}
        assert now() - start < 0.2

    run(main)


def test_maximum_shorter_than_a_step():
    """One request is free every 40 s, and the maximum is 30 s. Two requests begin to wait 25 s before the next one is free.
    The first takes it. The second would have to wait for 40 s more, so it raises right then."""

    async def main():
        server = FakeDiscord(3, 120, steps=True)
        http = client(delayed(server), max_ratelimit_timeout=30)
        await learn(http)
        start = now()
        await asyncio.gather(*(http.request(send()) for _ in range(3)))
        http._HTTPClient__session.handler = delayed(server, 30)  # type: ignore
        await asyncio.sleep(15)
        first = asyncio.create_task(http.request(send()))
        await asyncio.sleep(0)
        assert await outcome(http.request(send())) == 'RateLimited'
        assert now() - start == pytest.approx(40, abs=0.2)
        await first

    run(main)


def test_maximum_and_a_request_on_its_way():
    """Two requests of a step of 40 s are used, one by a request that is slow. A third one raises without waiting for it."""

    async def main():
        server = FakeDiscord(2, 80, steps=True)
        http = client(delayed(server), max_ratelimit_timeout=30)
        await learn(http)
        await http.request(send())
        http._HTTPClient__session.handler = delayed(server, 5)  # type: ignore
        slow = asyncio.create_task(http.request(send()))
        await asyncio.sleep(1)
        start = now()
        assert await outcome(http.request(send())) == 'RateLimited'
        assert now() - start < 0.1
        await slow

    run(main)


def test_cancelled_refused_request():
    """The refused request is cancelled while it waits for the next step. The others still wait until all are free."""

    async def main():
        server = FakeDiscord(5, 5, steps=True)
        http = client(delayed(server, 0))
        full(server)
        tasks = [asyncio.create_task(outcome(http.request(send()))) for _ in range(3)]
        await asyncio.sleep(0.5)
        assert http._buckets['H:1']._step == pytest.approx(1, abs=0.01)  # the body of the 429 has shown it
        tasks[0].cancel()
        assert await asyncio.gather(*tasks) == ['CancelledError', 'ok', 'ok']
        assert accepted(server) == pytest.approx([5, 5], abs=0.05)
        assert server.count('429') == 1, server.log
        await asyncio.sleep(1000)
        assert http._buckets['H:1'].is_inactive()
        start = now()
        full(server)
        await http.request(send())  # the next one can do the same
        assert now() - start == pytest.approx(1, abs=0.05)

    run(main)


def test_one_request_is_all_requests():
    """The body of a 429 names a bit less than its headers. In a bucket for a single request that can't be a step."""

    async def main():
        handler, sent = limits(too_many(4.8, bucket_headers(1, 0, 5)), ok(1, 0, 5))
        await client(handler).request(send())
        assert sent == pytest.approx([0, 5], abs=0.02)

    run(main)


@pytest.mark.parametrize('steps', [False, True], ids=['window', 'steps'])
def test_routes_that_share_a_bucket(steps):
    """Two routes find out that they share a bucket. The limiter that stays counts the steps for both."""

    async def main():
        server = FakeDiscord(5, 5, steps=steps)
        server.bucket_of = lambda url: ('H', 'x')  # type: ignore
        http = client(delayed(server))
        await asyncio.gather(*(http.request(route(kind)) for kind in (SEND, PINS) for _ in range(8)))
        assert server.count('429') == 0, server.log
        assert accepted(server)[-1] == pytest.approx(11 if steps else 15, abs=0.3)

    run(main)


def limits(*replies):
    """Answers with ``replies`` first, and then always with a success."""
    sent: List[float] = []
    rest = iter(replies)

    async def handler(url):
        sent.append(now())
        return next(rest, None) or ok(5, 4, 5)

    return handler, sent


@pytest.mark.parametrize('left', [0, 3])
def test_429_that_names_another_bucket(left):
    """A second limit of the route has its own bucket. The usual bucket stays, with its hash and its tokens."""

    async def main():
        handler, sent = limits(ok(5, 4, 5), too_many(2, bucket_headers(4, left, 8, 'OTHER')))
        http = client(handler)
        await http.request(send())
        bucket = http._buckets['H:1']
        refused = asyncio.create_task(http.request(send()))
        await asyncio.sleep(1)
        assert http._bucket_hashes == {send().key: 'H'}
        assert list(http._buckets) == ['H:1']
        assert http._buckets['H:1'] is bucket
        assert (bucket.limit, bucket.remaining, bucket.outgoing) == (5, 3, 1)
        await asyncio.gather(*(http.request(send()) for _ in range(3)))  # the other limit doesn't stop them
        assert now() == pytest.approx(1, abs=0.01)
        await refused
        assert sent[-1] == pytest.approx(2, abs=0.01)

    run(main)


def test_429_that_names_the_first_bucket():
    """Nobody knows the bucket of the route yet, so the one that the 429 names is the best guess."""

    async def main():
        handler, sent = limits(too_many(1, bucket_headers(5, 0, 5)))
        http = client(handler)
        await http.request(send())
        assert http._bucket_hashes == {send().key: 'H'}
        assert sent == pytest.approx([0, 1], abs=0.02)

    run(main)


def test_429_that_names_a_bucket_of_another_route():
    """A route moves to the bucket of another route, and a 429 is the first reply to say so."""

    async def main():
        handler, sent = limits(ok(5, 4, 5), ok(5, 0, 5, 'NEW'), too_many(4, bucket_headers(5, 0, 4, 'NEW')))
        http = client(handler)
        await http.request(route(SEND))
        await http.request(route(PINS))
        await http.request(route(SEND))
        assert set(http._bucket_hashes.values()) == {'NEW'}
        assert list(http._buckets) == ['NEW:1']
        assert sent == pytest.approx([0, 0, 0, 5], abs=0.02)

    run(main)


def test_success_that_names_another_bucket():
    """That is a new hash, and not a second limit."""

    async def main():
        handler, _ = limits(ok(5, 4, 5), ok(5, 4, 5, 'NEW'))
        http = client(handler)
        for _ in range(2):
            await http.request(send())
        assert http._bucket_hashes == {send().key: 'NEW'}
        assert list(http._buckets) == ['NEW:1']

    run(main)


def test_shared_429_uses_a_request():
    """A `shared` 429 names tokens that are left. Discord has counted the request, so its token is gone."""

    async def main():
        reply = too_many(1, {**bucket_headers(5, 3, 2), 'X-RateLimit-Scope': 'shared'})
        handler, sent = limits(ok(5, 4, 1), reply)
        http = client(handler)
        await http.request(send())
        task = asyncio.create_task(http.request(send()))
        await asyncio.sleep(0.5)
        assert http._buckets['H:1'].remaining == 3
        await task
        assert sent == pytest.approx([0, 0, 1], abs=0.02)

    run(main)


def test_5xx_in_a_bucket_with_steps():
    """A 502 says "0 left", but not when one request is free. Its retry waits until all are."""

    async def main():
        handler, sent = limits(FakeResponse(502, bucket_headers(5, 0, 3), {}))
        await client(handler).request(send())
        assert sent == pytest.approx([0, 3], abs=0.02)

    run(main)
