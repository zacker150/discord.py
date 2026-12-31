"""Each test states what SHOULD happen, so each one fails on the current library code.

Run: python -m pytest -q specs/http-ratelimit/repro
The numbers in seconds are on a fake clock.
"""

from __future__ import annotations

import asyncio
from typing import Any, List

import pytest

from discord.http import Route

from harness import FakeDiscord, FakeResponse, bucket_headers, client, ok, run, send, too_many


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


@pytest.mark.parametrize('first, second', [(2, 10), (10, 2)])
def test_GlobalOverlap(first, second):
    """Two requests are told different ends of the global limit. Nothing may be sent before the later one, 10 s."""

    async def main():
        replies = {'1': (0.1, too_many(first, is_global=True)), '2': (0.2, too_many(second, is_global=True))}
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
        for channel, when in ((3, 0.15), (4, 1)):  # between the two replies, and after them
            await asyncio.sleep(when - now())
            tasks.append(asyncio.create_task(http.request(send(channel))))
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


def test_TimeoutIgnored_token_left():
    """The same with 2 per 600 s. The headers say that the window is long while a token is still taken and then lost."""

    async def main():
        server = FakeDiscord(2, 600)
        sent = 0

        async def handler(url):
            nonlocal sent
            sent += 1
            if sent == 2:
                await asyncio.sleep(1)
                raise OSError('lost before Discord saw it')
            await asyncio.sleep(0.1)
            return server.handle(url)

        http = client(handler, max_ratelimit_timeout=30)
        tasks = [asyncio.create_task(outcome(http.request(send()))) for _ in range(3)]
        await asyncio.sleep(5)
        assert [task.done() and task.result() for task in tasks] == ['ok', 'OSError', 'RateLimited']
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


@pytest.mark.parametrize('clock', [True, False], ids=['with X-RateLimit-Reset', 'without'])
def test_StaleReset(clock):
    """A reply from the last window arrives late. It must not end the current window early."""

    async def main():
        server = FakeDiscord(2, 5)
        delays = iter([0.0, 2.0])

        async def handler(url):
            reply = server.handle(url)
            if not clock:
                del reply.headers['X-Ratelimit-Reset']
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


def test_SleeperOwnsReset_leak():
    """The sleeping request and the last waiting one are cancelled. The bucket is idle now, so it must become removable."""

    async def main():
        server = FakeDiscord(1, 5)

        async def handler(url):
            return server.handle(url)

        http = client(handler)
        first = asyncio.create_task(outcome(asyncio.wait_for(http.request(send()), 3)))
        await asyncio.sleep(1)
        await asyncio.gather(first, outcome(asyncio.wait_for(http.request(send()), 1)))
        await asyncio.sleep(10000)
        assert http._buckets['H:1'].is_inactive()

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


# -- replies ----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize('how', ['cancelled', 'connection lost'])
def test_LimitHeaderLost_body(how):
    """The headers say "0 left". That must count even if the body never arrives."""

    async def main():
        server = FakeDiscord(1, 5)

        class Broken(FakeResponse):
            async def text(self, encoding='utf-8'):
                await asyncio.sleep(1)
                raise OSError('connection lost')

        async def handler(url):
            reply = server.handle(url)
            if len(server.log) == 1:
                return Broken(200, reply.headers, None)
            return reply

        http = client(handler)
        await outcome(asyncio.wait_for(http.request(send()), 0.5 if how == 'cancelled' else 100))
        await http.request(send())
        assert server.count('429') == 0, server.log

    run(main)


def test_LimitHeaderLost_429():
    """Somebody else used up the bucket. After one 429 that says so, the others must wait."""

    async def main():
        server = FakeDiscord(5, 5)

        async def handler(url):
            await asyncio.sleep(0.1)
            return server.handle(url)

        http = client(handler)
        await http.request(send())
        await asyncio.sleep(1)
        server.buckets = {key: (5, end) for key, (_, end) in server.buckets.items()}
        first = asyncio.create_task(http.request(send()))
        await asyncio.sleep(1)
        await asyncio.gather(first, http.request(send()), http.request(send()))
        assert server.count('429') == 1, server.log

    run(main)


@pytest.mark.parametrize('is_global', [False, True])
def test_LimitHeaderLost_later_deadline(is_global):
    """A 429 names 1 s, and its headers 5 s. After a global one wait for both. Else one request is free after 1 s."""

    async def main():
        sent: List[float] = []

        async def handler(url):
            sent.append(now())
            if len(sent) == 1:
                return too_many(1, bucket_headers(5, 0, 5), is_global=is_global)
            return ok(5, 4, 5)

        await client(handler).request(send())
        assert sent == pytest.approx([0, 5 if is_global else 1], abs=0.01)

    run(main)


def test_RetryBeforeReset():
    """A 502 that says "0 left, resets in 5 s" must not be retried after 1 s."""

    async def main():
        sent: List[float] = []

        async def handler(url):
            sent.append(now())
            if len(sent) == 1:
                return FakeResponse(502, bucket_headers(5, 0, 5), {})
            return ok(5, 4, 5)

        await client(handler).request(send())
        assert sent == pytest.approx([0, 5], abs=0.01)

    run(main)


def test_RetryBeforeReset_too_long():
    """The same, but the reset is in 600 s and the maximum is 30 s: raise, don't wait and don't ask again."""

    async def main():
        sent: List[float] = []

        async def handler(url):
            sent.append(now())
            return FakeResponse(502, bucket_headers(5, 0, 600), {})

        assert await outcome(client(handler, max_ratelimit_timeout=30).request(send())) == 'RateLimited'
        assert len(sent) == 1

    run(main)


ODD_BODIES = {
    'infinity': {'retry_after': float('inf')},
    'nan': {'retry_after': float('nan')},
    'text': {'retry_after': 'soon'},
    'missing': {},
    'list': [],
}


@pytest.mark.parametrize('is_global', [False, True], ids=['bucket', 'global'])
@pytest.mark.parametrize('body', ODD_BODIES.values(), ids=ODD_BODIES)
def test_EndlessDelay_retry_after(body, is_global):
    """A 429 without a usable time is a normal HTTP error, and doesn't stop later requests."""

    async def main():
        replies = [FakeResponse(429, {}, {**body, 'global': True} if is_global and body != [] else body)]

        async def handler(url):
            return replies.pop() if replies else ok(5, 4, 5)

        http = client(handler)
        assert await outcome(asyncio.wait_for(http.request(send()), 3600)) == 'HTTPException'
        await asyncio.wait_for(http.request(send()), 3600)

    run(main)


@pytest.mark.parametrize('reset_after', ['inf', 'nan', 'soon', ''])
def test_EndlessDelay_header(reset_after):
    """The message was delivered. An odd time in the headers must not turn that into an error or a wait."""

    async def main():
        async def handler(url):
            return ok(5, 0, reset_after)

        http = client(handler)
        for _ in range(2):
            assert await outcome(asyncio.wait_for(http.request(send()), 3600)) == 'ok'

    run(main)


@pytest.mark.parametrize('where', ['itself', 'cause'])
@pytest.mark.parametrize('method', ['GET', 'DELETE'])
def test_ResetErrno(method, where):
    """Only macOS' and Windows' numbers for "connection reset" are known. Repeating a GET or DELETE is harmless."""

    async def main():
        calls = 0

        async def handler(url):
            nonlocal calls
            calls += 1
            if calls == 1:
                reset = ConnectionResetError(104, 'Connection reset by peer')
                if where == 'itself':
                    raise reset
                raise OSError(None, 'Can not write request body') from reset
            return ok(5, 4, 5)

        await client(handler).request(Route(method, '/channels/{channel_id}', channel_id=1))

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
        server.global_until = now() + 10
        limited = asyncio.create_task(http.request(send(2)))  # is told about the global limit
        await asyncio.sleep(2)
        first = asyncio.create_task(http.request(send()))
        await asyncio.sleep(1)
        for channel in range(3, 260):
            http.get_ratelimit(f'other:{channel}')
        second = asyncio.create_task(http.request(send()))
        while len(server.log) < 3:
            await asyncio.sleep(0.1)
        assert http._buckets['H:1'] is bucket
        await asyncio.gather(limited, first, second)

    run(main)
