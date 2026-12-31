"""Requests that get a 429 because somebody else uses the bucket, and limiters that become one more than once.

Somebody else is another limiter that counts the same bucket: in another process, or of a route whose replies name no hash.
"""

from __future__ import annotations

import asyncio
import collections
import random
from typing import Any, List

import pytest

from dup import dup
from fuzz import fuzz, scenario
from hang import hang
from harness import FakeDiscord, FakeResponse, bucket_headers, client, ok, run, send, token, too_many
from rename import rename
from test_repro import now, outcome

# -- limiters that become one -----------------------------------------------------------------------------------------


@pytest.mark.parametrize('steps', [False, True], ids=['window', 'steps'])
@pytest.mark.parametrize('limit, last', [(1, 40), (2, 20)])
def test_merged_twice(limit, last, steps):
    """Requests wait on a limiter that became a second one, and that one becomes a third. Everybody follows."""
    ends = hang(limit, steps=steps)
    assert len(ends) == 10, ends
    assert ends.pop('tokens counted for good') == 0
    assert max(ends.values()) < last


@pytest.mark.parametrize('steps', [False, True], ids=['window', 'steps'])
def test_new_hash_for_a_bucket(steps):
    """4 routes share a bucket that gets a new hash. No call fails or waits forever, and no token is lost."""
    total = sum((rename(seed, steps=steps) for seed in range(10)), collections.Counter())
    total['429'] = 0
    assert total == {'ok': 10 * 72, '429': 0}


@pytest.mark.parametrize('seed', range(40))
def test_merges_in_any_order(seed):
    """Limiters become one in any order, while requests use them, wait, are woken and are cancelled."""

    async def main():
        rnd = random.Random(seed)
        http = client(lambda url: None)  # type: ignore
        first = [http.get_ratelimit(str(i)) for i in range(5)]
        used: List[Any] = []
        waiting: List[Any] = []

        async def use(user):
            waiting.append(user)
            try:
                await user.acquire()
                used.append(user)
            finally:
                waiting.remove(user)

        tasks: List[asyncio.Task[None]] = []
        everybody = [token(bucket) for bucket in first]  # one for each limiter, only to see where it leads
        for _ in range(60):
            what = rnd.choice(['use', 'use', 'use', 'end', 'cancel', 'merge', 'move'])
            if what == 'use':
                tasks.append(asyncio.create_task(use(token(rnd.choice(first)))))
            elif what == 'end' and used:
                used.pop(rnd.randrange(len(used))).release()
            elif what == 'cancel' and tasks:
                rnd.choice(tasks).cancel()
            elif what in ('merge', 'move'):
                # Someone who uses one limiter learns that its bucket has the key of another one, or a new key
                key = str(rnd.randrange(5) if what == 'merge' else rnd.randrange(5, 8))
                http._share_ratelimit(key, rnd.choice(everybody).ratelimit)
            if rnd.random() < 0.6:
                await asyncio.sleep(0)  # else the next step comes while somebody is being woken
            for bucket in http._buckets.values():
                assert bucket.merged_into is None
                assert bucket.outgoing == sum(user.ratelimit is bucket for user in used), seed
        while used or waiting:
            while used:
                used.pop().release()
            await asyncio.sleep(0.01)
            assert now() < 10, 'somebody waits forever'
        await asyncio.sleep(1000)
        assert all(bucket.is_inactive() for bucket in http._buckets.values())

    run(main)


def test_merge_counts_the_requests_on_their_way():
    """3 requests are on their way, on two limiters of the same bucket of 5. Then 2 more may be sent."""

    async def main():
        http = client(lambda url: None)  # type: ignore
        first, second = (http.get_ratelimit(key) for key in 'ab')
        for bucket in (first, second):
            bucket.limit = bucket.remaining = bucket._left = 5
        async with token(first), token(first), token(second):
            http._share_ratelimit('b', first)
            assert (second.outgoing, second.available) == (3, 2)
        assert second.outgoing == 0

    run(main)


def test_merged_limiter_was_used_lately():
    """One limiter was used 400 s ago, the other one just now. Together they are in use, so the table keeps them."""

    async def main():
        http = client(lambda url: None)  # type: ignore
        http.get_ratelimit('old')
        await asyncio.sleep(400)
        http._share_ratelimit('old', http.get_ratelimit('new'))
        assert not http.get_ratelimit('old').is_inactive()

    run(main)


def test_merged_limiter_stays_in_the_table():
    """A request holds a token of a limiter that was merged. The survivor must not be removed as unused."""

    async def main():
        http = client(lambda url: None)  # type: ignore
        await asyncio.sleep(0)
        user = token(http.get_ratelimit('a'))
        async with user:
            await asyncio.sleep(1000)
            http._share_ratelimit('b', http.get_ratelimit('a'))
            http.get_ratelimit('c')
            http._share_ratelimit('c', user.ratelimit)
            survivor = user.ratelimit
            await asyncio.sleep(1000)
            for i in range(300):
                http.get_ratelimit(f'other {i}')
            assert http._buckets['a'] is http._buckets['b'] is http._buckets['c'] is survivor

    run(main)


# -- limiters that never become one -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    'kind, lowest, highest, calls, limit',
    [
        ('nohash', 0.02, 0.06, 12, 5),
        ('nohash', 0.05, 0.3, 12, 5),
        ('two', 0.02, 0.06, 30, 5),
        ('three', 0.02, 0.06, 12, 5),
        ('three', 0.05, 0.3, 12, 5),
        ('four', 0.02, 0.06, 12, 5),
        ('two', 0.02, 0.022, 12, 1),
    ],
)
def test_no_call_fails(kind, lowest, highest, calls, limit):
    """Each limiter hands out the whole bucket, so there are 429s. But every call gets through within five tries."""
    total = sum((dup(seed, kind, lowest, highest, calls, limit) for seed in range(8)), collections.Counter())
    assert total['failed'] == 0


@pytest.mark.parametrize('kind, calls', [('nohash', 12), ('two', 30), ('three', 12), ('four', 12)])
def test_few_calls_fail_with_steps(kind, calls):
    """Other limiters can take a step first, five times in a row. That is rare. Today most of these calls fail."""
    total = sum((dup(seed, kind, 0.02, 0.06, calls, steps=True) for seed in range(8)), collections.Counter())
    assert total['failed'] <= 0.03 * total['ok']


@pytest.mark.parametrize('steps', [False, True], ids=['window', 'steps'])
@pytest.mark.parametrize('seed', [51, 61, 1086, 1201, 1218, 1241, 1291, 2009, 93])
def test_random_traffic(seed, steps):
    """Runs in which limiters merge again and again, replies name no hash, and calls time out."""
    stats = fuzz(scenario(seed, faults=seed >= 1000, no_change=seed >= 2000), maximum=seed >= 2000, steps=steps)
    assert (stats['stuck runs'], stats['buckets that stay busy']) == (0, 0)


def warm(http, limit):
    """The limiter of ``send()`` knows its limit, and no window is open."""
    bucket = http.get_ratelimit(f'{send().key}:1')
    bucket.limit = bucket.remaining = bucket._left = limit
    return bucket


class Crowded:
    """A server where somebody else uses up the first window, which ends at 5 s. Notes who is sent when."""

    def __init__(self, delay: float = 0.1, limit: int = 3) -> None:
        self.server = FakeDiscord(limit, 5)
        self.server.bucket_of = lambda url: ('H', 'x')  # type: ignore
        self.server.buckets['x'] = (limit, 5.0)
        self.delay = delay
        self.sent: List[Any] = []

    async def handler(self, url: str) -> FakeResponse:
        name = asyncio.current_task().get_name()  # type: ignore
        self.sent.append((round(now(), 1), name))
        reply = self.server.handle(url)
        await asyncio.sleep(self.delay)
        return reply

    def call(self, http: Any, name: str) -> asyncio.Task[str]:
        return asyncio.create_task(outcome(http.request(send())), name=name)


def test_refused_request_goes_first():
    """a and b get a 429. When the window ends, a asks alone, b follows, and only then c, which was never sent."""

    async def main():
        crowd = Crowded()
        http = client(crowd.handler)
        warm(http, 2)
        tasks = [crowd.call(http, name) for name in 'abcde']
        assert await asyncio.gather(*tasks) == ['ok'] * 5
        assert crowd.sent == [(0, 'a'), (0, 'b'), (5.1, 'a'), (5.2, 'b'), (5.2, 'c'), (10.2, 'd'), (10.2, 'e')]

    run(main)


def test_who_was_refused_more_often_goes_first():
    async def main():
        http = client(lambda url: None)  # type: ignore
        bucket = http.get_ratelimit('x')
        order = []

        async def use(name, user):
            async with user:
                order.append(name)

        users = []
        for name, refusals in (('new', 0), ('once', 1), ('three times', 3), ('twice', 2), ('last', 0)):
            users.append((name, token(bucket)))
            async with users[-1][1] as user:
                for _ in range(refusals):
                    await user.acquire_again(0, has_steps=False)
        async with token(bucket):
            tasks = [asyncio.create_task(use(*user)) for user in users]
            await asyncio.sleep(1)
        await asyncio.gather(*tasks)
        assert order == ['three times', 'twice', 'once', 'new', 'last']

    run(main)


@pytest.mark.parametrize('what', ['slow', 'cancelled'])
def test_nobody_waits_long_for_the_one_that_asks(what):
    """a asks what is left in the new window. Its reply takes 100 s, or it is cancelled. The others go after 1 s."""

    async def main():
        crowd = Crowded()
        http = client(crowd.handler)
        warm(http, 1)
        tasks = [crowd.call(http, 'a')]
        await asyncio.sleep(1)
        crowd.delay = 100
        http.get_ratelimit('H:1').limit = 3
        tasks += [crowd.call(http, name) for name in 'bc']
        await asyncio.sleep(4.5)
        if what == 'cancelled':
            tasks[0].cancel()
        await asyncio.gather(*tasks)
        assert crowd.sent == [(0, 'a'), (5.1, 'a'), (6.1, 'b'), (6.1, 'c')]

    run(main)


def test_new_request_waits_for_the_one_that_asks():
    """a asks at 5.1 s, and its reply arrives at 5.2 s. b is called in between."""

    async def main():
        crowd = Crowded()
        http = client(crowd.handler)
        warm(http, 1)
        first = crowd.call(http, 'a')
        await asyncio.sleep(1)
        http.get_ratelimit('H:1').limit = 3
        await asyncio.sleep(4.12)
        await asyncio.gather(first, crowd.call(http, 'b'))
        assert [round(when, 1) for when, _ in crowd.sent] == [0, 5.1, 5.2]

    run(main)


def test_the_one_that_asks_is_cancelled():
    """The bucket allows one request per window. a asks and is cancelled, and b goes at once."""

    async def main():
        crowd = Crowded(limit=1)
        http = client(crowd.handler)
        warm(http, 1)
        tasks = [crowd.call(http, 'a'), crowd.call(http, 'b')]
        await asyncio.sleep(1)
        crowd.delay = 100
        await asyncio.sleep(4.5)
        tasks[0].cancel()
        await asyncio.sleep(0.1)
        assert crowd.sent == [(0, 'a'), (5.1, 'a'), (5.5, 'b')]
        tasks[1].cancel()
        await asyncio.gather(*tasks)

    run(main)


def test_slow_body_of_a_429():
    """The body arrives after the window. It says nothing about the next one: b still asks alone."""

    async def main():
        crowd = Crowded(delay=0.5)

        async def handler(url):
            reply = await crowd.handler(url)
            if reply.status == 429:
                reply._body_delay = 5.2  # until 5.7 s
            return reply

        http = client(handler)
        warm(http, 3)
        tasks = [crowd.call(http, 'a')]
        await asyncio.sleep(1)
        tasks += [crowd.call(http, name) for name in 'bcd']
        await asyncio.gather(*tasks)
        assert crowd.sent[:3] == [(0, 'a'), (5.5, 'b'), (6, 'a')]
        assert crowd.server.count('429') == 1

    run(main)


def test_last_refusal():
    """The request a has used up its tries. It leaves the first place in the next window to b."""

    async def main():
        sent: List[Any] = []

        async def handler(url):
            name = asyncio.current_task().get_name()  # type: ignore
            sent.append((round(now()), name))
            return too_many(5, bucket_headers(5, 0, 5)) if name == 'a' else ok(5, 4, 5)

        http = client(handler)
        tasks = [asyncio.create_task(outcome(http.request(send())), name=name) for name in 'ab']
        assert await asyncio.gather(*tasks) == ['HTTPException', 'ok']
        assert sent == [(0, 'a'), (5, 'a'), (10, 'a'), (15, 'a'), (20, 'a'), (25, 'b')]
        assert now() == pytest.approx(25, abs=0.1)

    run(main)


def test_a_request_is_sent_five_times_at_most():
    """The bucket is always empty. The request fails after five 429s, and its token is free again."""

    async def main():
        sent: List[float] = []

        async def handler(url):
            sent.append(now())
            return too_many(5, bucket_headers(5, 0, 5))

        http = client(handler)
        assert await outcome(http.request(send())) == 'HTTPException'
        assert sent == pytest.approx([0, 5, 10, 15, 20], abs=0.1)
        assert http._buckets['H:1'].outgoing == 0

    run(main)


@pytest.mark.parametrize('window, result', [(20, 'ok'), (40, 'RateLimited')])
def test_refused_request_and_the_maximum(window, result):
    """The maximum is 30 s. A refused request waits for 20 s, but not for 40 s."""

    async def main():
        sent: List[float] = []

        async def handler(url):
            sent.append(now())
            return ok(5, 4, 5) if now() >= window - 0.1 else too_many(window, bucket_headers(5, 0, window))

        http = client(handler, max_ratelimit_timeout=30)
        assert await outcome(http.request(send())) == result
        assert sent == pytest.approx([0, 20] if result == 'ok' else [0], abs=0.1)
        assert http._buckets['H:1'].outgoing == 0

    run(main)


def test_global_limit_of_an_empty_bucket_and_the_maximum():
    """The maximum is 30 s, and a global 429 says that the bucket is empty for 100 s. A global limit never raises."""

    async def main():
        replies = [too_many(2, bucket_headers(5, 0, 100), is_global=True)]

        async def handler(url):
            return replies.pop() if replies else ok(5, 4, 5)

        http = client(handler, max_ratelimit_timeout=30)
        assert await outcome(http.request(send())) == 'ok'
        assert now() == pytest.approx(100, abs=0.1)

    run(main)


def test_another_limit_that_lasts_longer():
    """A 429 says "0 left, resets in 2 s", but also "retry after 8 s". Only that request waits for 8 s."""

    async def main():
        sent: List[Any] = []

        async def handler(url):
            sent.append((round(now()), asyncio.current_task().get_name()))  # type: ignore
            return too_many(8, bucket_headers(5, 0, 2)) if len(sent) == 1 else ok(5, 3, 5)

        http = client(handler)
        tasks = [asyncio.create_task(http.request(send()), name=name) for name in 'ab']
        await asyncio.gather(*tasks)
        assert sent == [(0, 'a'), (2, 'b'), (8, 'a')]

    run(main)


def test_refused_request_and_a_second_bucket():
    """The route changes back and forth between two buckets. The window of the other one ends first. That is no reason to go."""

    async def main():
        sent: List[float] = []

        async def handler(url):
            sent.append(now())
            number = len(sent)
            await asyncio.sleep(0.1 * number)
            if number == 1:
                return too_many(4, bucket_headers(5, 0, 4))
            return ok(5, 4, 1, 'OTHER')

        http = client(handler)
        warm(http, 5)
        await asyncio.gather(http.request(send()), http.request(send()))
        assert sent == pytest.approx([0, 0, 4], abs=0.02)

    run(main)


def test_refused_request_that_is_cancelled():
    """It waits for the next window and gives up. Nothing is left of it, and the next request goes on time."""

    async def main():
        crowd = Crowded()
        http = client(crowd.handler)
        first = crowd.call(http, 'a')
        await asyncio.sleep(1)
        first.cancel()
        assert await first == 'CancelledError'
        assert now() < 1.1
        assert await crowd.call(http, 'b') == 'ok'
        assert crowd.sent == [(0, 'a'), (5.1, 'b')]
        await asyncio.sleep(1000)
        assert all(bucket.is_inactive() for bucket in http._buckets.values())

    run(main)


def test_token_of_a_refused_request():
    """The body of a 429 arrives in the next window. Discord didn't count the request, so all 5 tokens are free."""

    async def main():
        sent: List[float] = []

        async def handler(url):
            sent.append(round(now(), 1))
            if len(sent) == 1:
                reply = too_many(2, bucket_headers(5, 0, 2))
                reply._body_delay = 6
                return reply
            return ok(5, 5 - (len(sent) - 1), 5)

        http = client(handler)
        warm(http, 5)
        first = asyncio.create_task(http.request(send()))
        await asyncio.sleep(3)
        await http.request(send())
        await asyncio.gather(first, *(http.request(send()) for _ in range(3)))
        assert sent == [0, 3, 3, 3, 3, 6]

    run(main)


def test_new_requests_get_their_turn():
    """Two processes use one bucket all the time. Nobody waits much longer than the bucket is overloaded."""

    async def main():
        server = FakeDiscord(5, 5)
        server.bucket_of = lambda url: ('H', 'x')  # type: ignore
        rnd = random.Random(1)

        async def handler(url):
            await asyncio.sleep(rnd.uniform(0.02, 0.06))
            reply = server.handle(url)
            await asyncio.sleep(rnd.uniform(0.02, 0.06))
            return reply

        clients = [client(handler) for _ in range(2)]
        waited: List[float] = []

        async def call(http, when):
            await asyncio.sleep(when)
            await http.request(send())
            waited.append(now() - when)

        # 0.8 requests per second for 500 s. The bucket allows 1.
        await asyncio.gather(*(call(rnd.choice(clients), rnd.uniform(0, 500)) for _ in range(400)))
        assert max(waited) < 40

    run(main)


# -- the tests themselves ---------------------------------------------------------------------------------------------


def test_exceptions_in_callbacks_are_noticed():
    """Nothing awaits a timer. An exception there must fail the test anyway."""

    async def main():
        asyncio.get_running_loop().call_later(1, lambda: 1 / 0)
        await asyncio.sleep(2)

    with pytest.raises(AssertionError, match='division by zero'):
        run(main)
