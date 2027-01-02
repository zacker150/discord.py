"""Tests how HTTPClient handles rate limits and errors. Discord and the clock are the fakes in tests/fakes.

The sections have the names of the bugs in specs/http-ratelimit/README.md.
"""

from __future__ import annotations

import asyncio
import collections
import json
import math
import random
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterable, List, Optional
from unittest.mock import Mock, patch

import pytest

from discord import http as http_module
from discord.http import HTTPClient, Route

from fakes import clock
from fakes.http import Bucket, FakeSession, Fault, Limits, Rest

EPOCH = 1700000000.0  # what Discord's clock shows when the clock of the loop shows 0
OTHER = {'User-Agent': 'another program with the same token', 'Authorization': 'Bot bot'}
SEND = ('POST', '/channels/{channel_id}/messages/{name}')
PINS = ('GET', '/channels/{channel_id}/pins')
TYPING = ('POST', '/channels/{channel_id}/typing')
# time.monotonic() stays real, so that code which mixes it up with the clock of the loop fails
fake_clock = clock.fake_clock(patch_time=False)


def now() -> float:
    return asyncio.get_running_loop().time()


@dataclass
class Trip:
    """What happens to one request."""

    there: float = 0  # seconds until Discord has it
    back: float = 0  # seconds until the headers of the reply arrive
    body: float = 0  # seconds until the body arrives after that
    reply: Any = None  # instead of the reply of the fake: an exception, or a function that returns status, headers and data
    status: Optional[int] = None  # replaces only the status, for example with 502
    change: Optional[Callable[[Any], Any]] = None  # changes the headers
    lost: bool = False  # the connection breaks after Discord has counted the request


class Server(Rest):
    """The shared fake. All routes of a channel use one bucket: `limit` requests per window, or one per step."""

    def __init__(self, limit: int = 5, seconds: float = 5, *, steps: bool = False) -> None:
        # The headers are rounded to milliseconds. A real request is on its way for longer than that.
        super().__init__(limits=Limits(global_limit=math.inf, grace=0.001))
        self.trip = Trip()
        self.use(Bucket('H', limit, seconds / limit if steps else seconds, fixed=not steps))
        self.mount(self.Reply(), ('*', '/.+'))

    class Reply:
        def handle(self, *args, **kwargs):
            return 200, {}, {'id': '1'}

    def use(self, bucket: Bucket, path: str = '/.+') -> None:
        """From now on, these routes use this bucket."""
        self.limits.bind(bucket, ('*', path))

    def exchange(self, *args, **kwargs):
        trip, self.trip = self.trip, Trip()
        request, (status, headers, data) = super().exchange(*args, **kwargs)
        if trip.change is not None:
            trip.change(headers)
        if trip.status is not None:
            status = request.status = trip.status
        return request, (status, headers, data)

    def others(self, count: int = 1, channel: int = 1) -> None:
        """Another program sends requests."""
        for _ in range(count):
            self.handle('POST', f'/channels/{channel}/messages', {}, None, asyncio.get_running_loop().time, headers=OTHER)

    def times(self, status: Optional[int] = 200) -> List[float]:
        """When Discord got the requests with this status, or all."""
        return [request.at - EPOCH for request in self.requests if status in (None, request.status)]

    def names(self) -> List[Any]:
        """When Discord got each request, and the last letter of its path."""
        return [(round(request.at - EPOCH, 1), request.path[-1]) for request in self.requests]

    def count(self, status: int) -> int:
        return len(self.times(status))


class Session(FakeSession):
    def __init__(self, server: Server, trips: Iterable[Trip], then: Trip) -> None:
        super().__init__(server, now=asyncio.get_running_loop().time)
        self.trips, self.then = iter(trips), then

    @asynccontextmanager
    async def request(self, method, url, **kwargs):  # type: ignore
        trip = next(self.trips, self.then)
        if trip.there:
            await asyncio.sleep(trip.there)
        reply = trip.reply() if callable(trip.reply) else trip.reply
        if trip.lost:
            reply = OSError('connection lost')
        self.rules.trip = trip
        self.rules.plans.append(Fault(reply, after=trip.lost, delay=trip.back, body_delay=trip.body))
        async with super().request(method, url, **kwargs) as response:
            yield response


def client(server: Server, trips: Iterable[Trip] = (), then: Trip = Trip(), *, maximum: Optional[float] = None) -> Any:
    """`trips` are for the first requests, and `then` is for all others."""
    http: Any = HTTPClient(asyncio.get_running_loop(), max_ratelimit_timeout=maximum)
    http.token = 'bot'
    change_trips(http, server, trips, then)
    return http


def change_trips(http: Any, server: Server, trips: Iterable[Trip] = (), then: Trip = Trip()) -> None:
    http._HTTPClient__session = Session(server, trips, then)


def answer(status: int, left: int, reset_after: Any, *, limit: int = 5, bucket: str = 'H', body: Any = None):
    """A reply that Discord sends when the request arrives."""

    def reply():
        headers = {
            'Via': '1.1 google',
            'X-RateLimit-Limit': str(limit),
            'X-RateLimit-Remaining': str(left),
            'X-RateLimit-Reset-After': str(reset_after),
            'X-RateLimit-Bucket': bucket,
        }
        if not isinstance(reset_after, str):
            headers['X-RateLimit-Reset-After'] = f'{reset_after:.3f}'
            headers['X-RateLimit-Reset'] = f'{EPOCH + now() + reset_after:.3f}'
        return status, headers, {} if body is None else body

    return reply


def refusal(retry_after: Any, left: Optional[int] = None, reset_after: float = 0, *, is_global: bool = False, **kwargs: Any):
    """A 429. Without `left` it has no headers about a bucket."""
    body = {'retry_after': retry_after, 'global': is_global}
    if left is None:
        return lambda: (429, {'Via': '1.1 google'}, body)
    return answer(429, left, reset_after, body=body, **kwargs)


def route(kind: Any = SEND, channel: int = 1, name: str = 'x') -> Route:
    return Route(*kind, channel_id=channel, name=name)


async def send(
    http: Any, count: int = 1, *, at: Optional[float] = None, channel: int = 1, kind: Any = SEND, name: str = 'x'
) -> Any:
    """Sends requests at the same time, and waits for the replies."""
    if at is not None:
        await asyncio.sleep(at - now())
    return await asyncio.gather(*(http.request(route(kind, channel, name)) for _ in range(count)))


async def outcome(coro: Any) -> str:
    try:
        await coro
    except (Exception, asyncio.CancelledError) as e:
        return type(e).__name__
    return 'ok'


start = asyncio.create_task


def close(*times: float, by: float = 0.02) -> Any:
    return pytest.approx(list(times), abs=by)


async def learn(http: Any) -> None:
    """The client finds out what kind of bucket it is. Then all requests are free again."""
    await send(http)
    await asyncio.sleep(200)
    await send(http, 2)
    await asyncio.sleep(200)


def token(bucket: Any) -> Any:
    """What a request holds while it uses a bucket."""
    return http_module._RatelimitToken(bucket)


# -- ResetErrno


@pytest.mark.parametrize('where', ['itself', 'cause'])
@pytest.mark.parametrize('method', ['GET', 'DELETE'])
@fake_clock
async def test_connection_reset(method, where):
    """A GET or DELETE is sent again after a reset on every platform, not only with the numbers of macOS and Windows."""
    error: OSError = ConnectionResetError(104, 'Connection reset by peer')
    if where == 'cause':
        cause, error = error, OSError(None, 'Can not write request body')
        error.__cause__ = cause
    server = Server()
    await client(server, [Trip(reply=error)]).request(route((method, '/channels/{channel_id}')))
    assert server.times(None) == close(0, 1)


@pytest.mark.parametrize('errno, tries', [(54, 5), (10054, 5), (104, 1)])
@fake_clock
async def test_post_after_connection_reset(errno, tries):
    """Discord may have handled the POST. It is not sent again on more platforms than before."""
    server = Server()
    http = client(server, then=Trip(reply=ConnectionResetError(errno, 'Connection reset by peer')))
    assert await outcome(send(http)) == 'ConnectionResetError'
    assert len(server.requests) == tries


# -- EndlessDelay


NO_TIME = {
    'infinity': {'retry_after': math.inf},
    'nan': {'retry_after': math.nan},
    'text': {'retry_after': 'soon'},
    'true': {'retry_after': True},
    'too large for a float': {'retry_after': 10**400},
    'missing': {},
    'list': [],
}


@pytest.mark.parametrize('is_global', [False, True], ids=['bucket', 'global'])
@pytest.mark.parametrize('body', NO_TIME.values(), ids=NO_TIME)
@fake_clock
async def test_429_without_a_time(body, is_global):
    """It is a normal HTTP error, and doesn't stop later requests."""
    if is_global and isinstance(body, dict):
        body = {**body, 'global': True}
    # Not every JSON library reads infinity, so the client gets it as text that json reads
    http = client(Server(), [Trip(reply=(429, {'Via': '1.1 google'}, json.dumps(body).encode()))])
    with patch_json():
        assert await outcome(asyncio.wait_for(send(http), 3600)) == 'HTTPException'
        await asyncio.wait_for(send(http), 3600)


def patch_json():
    return patch('discord.utils._from_json', json.loads)


@pytest.mark.parametrize('reset_after', ['inf', 'nan', 'soon', ''])
@fake_clock
async def test_odd_time_in_the_headers(reset_after):
    """The message was delivered. That is no error, and nobody has to wait."""
    http = client(Server(), then=Trip(reply=answer(200, 0, reset_after)))
    for _ in range(2):
        assert await outcome(asyncio.wait_for(send(http), 3600)) == 'ok'


@pytest.mark.parametrize('reset', ['1e12', '1e20'])
@fake_clock
async def test_date_that_python_cannot_show(reset):
    """With assume_unsync_clock=False, the client uses the date in X-RateLimit-Reset."""
    http = client(Server(), then=Trip(change=lambda headers: headers.update({'X-RateLimit-Reset': reset})))
    http.use_clock = True
    for _ in range(2):
        assert await outcome(asyncio.wait_for(send(http), 3600)) == 'ok'


@fake_clock
async def test_cloudflare_ban_is_not_retried():
    server = Server()
    http = client(server, then=Trip(reply=lambda: (429, {}, {'retry_after': 1})))
    assert await outcome(send(http)) == 'HTTPException'
    assert len(server.requests) == 1


# -- GlobalCancel, GlobalOverlap, GlobalIgnored, GlobalRaises


@fake_clock
async def test_caller_gives_up_during_the_global_limit():
    server = Server()
    server.limits.global_until = EPOCH + 10
    http = client(server)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(send(http), 3)
    await asyncio.wait_for(send(http, channel=2), 3600)
    assert server.times() == close(10)


@pytest.mark.parametrize('first, second', [(2, 10), (10, 2)])
@fake_clock
async def test_two_ends_of_the_global_limit(first, second):
    """Two requests are told different ends. Nobody sends before the later one."""
    server = Server()
    trips = [Trip(back=0.1, reply=refusal(first, is_global=True)), Trip(back=0.2, reply=refusal(second, is_global=True))]
    http = client(server, trips)
    await asyncio.gather(*(send(http, at=at, channel=channel) for channel, at in enumerate([0, 0, 0.15, 1])))
    # The third request is sent before anybody knows of the second end
    assert [when for when in server.times(None) if 0.2 < when < 10] == []


@fake_clock
async def test_waiting_requests_respect_the_global_limit():
    """They wait for a token when another request is told about the global limit."""
    server = Server(1, 2)
    http = client(server, then=Trip(there=0.1))
    waiting = start(send(http, 3))
    await asyncio.sleep(1)
    server.limits.global_until = EPOCH + 30
    await asyncio.gather(waiting, send(http, channel=2))
    assert server.count(429) == 1


@fake_clock
async def test_global_limit_never_raises():
    """RateLimited's docs: "This is not raised during global ratelimits." """
    server = Server()
    server.limits.global_until = EPOCH + 40
    http = client(server, maximum=30)
    results = asyncio.gather(outcome(send(http)), outcome(send(http, at=1, channel=2)))
    assert await results == ['ok', 'ok']
    assert server.count(429) == 1


@fake_clock
async def test_waiting_for_the_global_limit_uses_the_bucket():
    """So the limiter isn't removed as unused, and all requests of the bucket use the same one."""
    server = Server()
    http = client(server, then=Trip(there=1))
    await send(http)
    bucket = http._buckets['H:1']
    await asyncio.sleep(301)
    server.limits.global_until = EPOCH + now() + 10
    limited = start(send(http, channel=2))
    await asyncio.sleep(2)
    first = start(send(http))
    await asyncio.sleep(1)
    for channel in range(260):
        http.get_ratelimit(f'other:{channel}')
    await asyncio.gather(limited, first, send(http))
    assert http._buckets['H:1'] is bucket


@fake_clock
async def test_global_limit_ends_on_time():
    """An empty bucket (600 s) doesn't make the global limit (2 s) longer for other buckets."""
    server = Server()
    http = client(server, [Trip(reply=refusal(2, 0, 600, is_global=True))])
    first = start(outcome(send(http)))
    await send(http, at=1, channel=2)
    assert now() == pytest.approx(2, abs=0.02)
    first.cancel()


class Restarted:
    """Runs functions in one event loop after the other, all with the same HTTPClient."""

    def __init__(self, server: Server) -> None:
        self.server = server
        self.http: Any = None

    async def login(self) -> None:
        if self.http is None:
            self.http = client(self.server)
            self.http.connector = Mock(closed=False)
        self.http.loop = asyncio.get_running_loop()
        session = Session(self.server, [Trip(reply=(200, {}, {}))], Trip(there=0.1))
        with patch('aiohttp.ClientSession', lambda **kwargs: session):
            await self.http.static_login('bot')

    def run(self, main: Any, start: float = 0) -> None:
        async def inner():
            await self.login()
            await main(self.http)

        clock.run(inner(), start=start, patch_time=False)


def test_global_limit_of_the_last_loop():
    """The clock of the next loop can start anywhere, so the end of the old limit means nothing there."""
    server = Server()
    bot = Restarted(server)

    async def first(http):
        server.limits.global_until = EPOCH + 1000
        assert await outcome(asyncio.wait_for(send(http), 2)) == 'TimeoutError'

    async def second(http):
        server.limits.global_until = 0
        await send(http, channel=2)
        assert now() < 1

    bot.run(first)
    bot.run(second)


def test_global_limit_after_a_second_login():
    """In the same loop the client still knows it, so the login waits too."""
    server = Server()
    bot = Restarted(server)

    async def main(http):
        server.limits.global_until = EPOCH + 5
        assert await outcome(asyncio.wait_for(send(http), 2)) == 'TimeoutError'
        await bot.login()
        assert now() == pytest.approx(5, abs=0.5)
        await send(http)

    bot.run(main)
    assert server.count(429) == 1


# -- SleeperOwnsReset, CancelSleeps


@fake_clock
async def test_request_that_waits_for_the_window_is_cancelled():
    """Then the next one doesn't wait for a second window."""
    server = Server(1)
    http = client(server)
    first = start(outcome(asyncio.wait_for(send(http, 2), 4)))
    await send(http, at=1)
    await first
    assert server.times()[:2] == close(0, 5)


@fake_clock
async def test_request_that_fails_ends_at_once():
    """It fails near the end of the window. It doesn't wait, and the next window begins on time."""
    server = Server(2)
    http = client(server, [Trip(), Trip(back=4, lost=True)])
    await send(http)
    failed = start(outcome(send(http)))
    await send(http, at=1)
    assert await failed == 'OSError'
    assert server.times(200)[-1] == pytest.approx(5, abs=0.02)


@fake_clock
async def test_cancelled_requests_leave_nothing_behind():
    http = client(Server(1))
    await send(http)
    for _ in range(2):
        assert await outcome(asyncio.wait_for(send(http), 1)) == 'TimeoutError'
    await asyncio.sleep(1000)
    assert http._buckets['H:1'].is_inactive()


@fake_clock
async def test_cancelled_request_ends_at_once():
    """wait_for(..., 3) ends after 3 s, not after 3 s plus the rest of the window."""
    http = client(Server(2, 600), [Trip(), Trip(there=100)])
    await send(http)
    assert await outcome(asyncio.wait_for(send(http), 3)) == 'TimeoutError'
    assert now() == pytest.approx(3, abs=0.02)


@fake_clock
async def test_waiters_behind_cancelled_ones():
    """Two waiters gave up. That doesn't use up the tokens of the next window."""
    server = Server(2)
    http = client(server)
    tasks = [start(outcome(send(http))) for _ in range(6)]
    await asyncio.sleep(1)
    for task in tasks[2:4]:
        task.cancel()
    await asyncio.gather(*tasks)
    assert now() < 6


@fake_clock
async def test_woken_waiter_passes_its_token_on():
    """The waiter is woken and cancelled in the same moment. The next one gets the token."""
    bucket = client(Server()).get_ratelimit('x')
    async with token(bucket):
        first, second = (start(outcome(token(bucket).__aenter__())) for _ in range(2))
        await asyncio.sleep(1)
    first.cancel()
    await asyncio.sleep(0.1)
    assert second.done()


@fake_clock
async def test_waiters_are_served_in_order():
    server = Server(2)
    http = client(server, then=Trip(there=0.1))
    await asyncio.gather(*(send(http, name=name) for name in '0123456'))
    assert [request.path[-1] for request in server.requests] == list('0123456')


@fake_clock
async def test_ten_at_once():
    """One request finds the bucket. Then as many go as are free, and the others when the window ends."""
    server = Server()
    await send(client(server, then=Trip(back=0.05)), 10)
    assert server.times() == close(*[0] * 5, *[5] * 5, by=0.1)


@fake_clock
async def test_timer_that_fires_early():
    """The clock of a loop can be so coarse that this happens."""
    server = Server(1)
    http = client(server)
    await send(http)
    http._buckets['H:1']._on_timer()
    await send(http)
    assert server.times(None) == close(0, 5)


@fake_clock
async def test_refused_request_of_another_program_goes_first():
    """Both programs try again when the window ends. The one that Discord has refused reaches it before the other one."""
    server = Server(1)
    first, second = client(server), client(server)
    waiting = start(send(first, 2))
    await asyncio.sleep(0)
    await asyncio.gather(waiting, send(second, name='b', at=1))
    assert [name for when, name in server.names() if when == 5] == ['b', 'x']


@fake_clock
async def test_clock_of_the_event_loop():
    """Only that clock counts. A loop can have a clock of its own, which must not run out of step with the timer."""
    server = Server(1, 3600)
    http = client(server)
    with patch('time.monotonic', lambda: 0.0):
        await send(http, 2)
    assert server.times() == close(0, 3600)
    assert server.count(429) == 0


# -- TimeoutIgnored, TokensRefused


@fake_clock
async def test_window_that_is_longer_than_the_maximum():
    """The bucket is empty for 600 s, and the maximum is 30 s. Raise without asking Discord."""
    server = Server(1, 600)
    http = client(server, then=Trip(there=0.1), maximum=30)
    results = await asyncio.gather(*(outcome(send(http)) for _ in range(3)))
    assert [*results, await outcome(send(http))] == ['ok', *['RateLimited'] * 3]
    assert len(server.requests) == 1


@fake_clock
async def test_maximum_while_a_token_is_on_its_way():
    """The same with 2 per 600 s. One request says that the window is long, and the other one is slow."""
    http = client(Server(2, 600), [Trip(), Trip(there=1, reply=OSError('lost'))], maximum=30)
    tasks = [start(outcome(send(http))) for _ in range(3)]
    await asyncio.sleep(5)
    assert [task.done() and task.result() for task in tasks] == ['ok', 'OSError', 'RateLimited']


@fake_clock
async def test_maximum_does_not_matter_while_tokens_are_left():
    http = client(Server(5, 600), maximum=30)
    assert [await outcome(send(http)) for _ in range(5)] == ['ok'] * 5


# -- EvictsLive


@fake_clock
async def test_empty_bucket_is_not_forgotten():
    """2 per 600 s, like renaming a channel. After 300 idle seconds the bucket is still empty."""
    server = Server(2, 600)
    http = client(server)
    await send(http, 2)
    await asyncio.sleep(301)
    for channel in range(260):
        http.get_ratelimit(f'other:{channel}')
    third = start(send(http))
    await asyncio.sleep(1)
    assert len(server.requests) == 2
    await third


@pytest.mark.parametrize('what', ['on its way', 'waiting'])
@fake_clock
async def test_bucket_in_use_is_not_forgotten(what):
    """A request needs more than 300 s, or many wait and the window has just ended."""
    http = client(Server(1, 600), [Trip()], Trip(there=400 if what == 'on its way' else 0))
    await send(http)
    bucket = http._buckets['H:1']
    await asyncio.sleep(601 if what == 'on its way' else 1)
    task = start(outcome(send(http, 1 if what == 'on its way' else 3)))
    await asyncio.sleep(350)
    if what == 'waiting':
        bucket.reset()  # as the timer does. Nobody whom it woke has run yet.
    for channel in range(260):
        http.get_ratelimit(f'other:{channel}')
    assert http._buckets['H:1'] is bucket
    task.cancel()


@fake_clock
async def test_bucket_that_was_used_lately_is_not_forgotten():
    http = client(Server())
    await send(http)
    await asyncio.sleep(400)
    assert http._buckets['H:1'].is_inactive()
    await send(http)
    await asyncio.sleep(200)
    assert not http._buckets['H:1'].is_inactive()


# -- Counting tokens


@fake_clock
async def test_requests_on_their_way_are_counted():
    """10 at once, and one more a moment later. The client counts them all itself."""
    server = Server()
    http = client(server, [Trip(back=0.1 * i) for i in range(1, 12)])
    await asyncio.gather(send(http, 10), send(http, at=0.35))
    assert server.count(429) == 0


@fake_clock
async def test_request_on_its_way_counts_in_the_next_window():
    """It was sent in the last window, but Discord gets it in this one."""
    server = Server()
    http = client(server, [Trip(), Trip(there=3)])
    await asyncio.gather(send(http), send(http, at=4), send(http, 5, at=5.5))
    assert server.count(429) == 0


@fake_clock
async def test_lost_request_keeps_its_token():
    """The window is over, and no reply of the next one is there yet. Discord may have counted the lost request."""
    server = Server()
    http = client(server, [Trip(), Trip(back=0.1, lost=True)], Trip(back=1))
    await send(http)
    await asyncio.sleep(6)
    first = start(outcome(send(http, 4)))
    await asyncio.sleep(0.5)
    more = start(send(http, 2))
    await asyncio.sleep(0.4)
    assert len(server.requests) == 6  # 5 in the new window, and one waits
    await asyncio.gather(first, more)


@fake_clock
async def test_hidden_limit_stops_nobody_else():
    """A 429 with tokens left is about another limit of that request only."""
    server = Server()
    http = client(server)
    await learn(http)
    begin = now()
    change_trips(http, server, [Trip(back=0.3, reply=refusal(50, 3, 600))], Trip(back=0.3, reply=answer(200, 0, 5)))
    limited = start(send(http))
    await asyncio.sleep(1)
    await send(http)
    await send(http, 2)
    await limited
    assert [when - begin for when in server.times(None)[-5:]] == close(0, 1, 6.3, 6.3, 50.3, by=0.1)


@pytest.mark.parametrize('status', [502, 429])
@fake_clock
async def test_nothing_to_wait_for_after_the_last_try(status):
    retry = Trip(reply=lambda: (status, {'Via': '1.1 google'}, {'retry_after': 1}))
    server = Server()
    task = start(outcome(send(client(server, [retry] * 4, Trip(reply=answer(status, 0, 600, body={'retry_after': 1}))))))
    await asyncio.sleep(40)
    assert len(server.requests) == 5
    assert task.done()


# -- A second event loop


def test_window_of_the_last_loop_is_still_open():
    """The client starts again without knowledge. It gets one 429 and then waits for the right time."""
    server = Server(2, 60)
    bot = Restarted(server)

    async def main(http):
        await send(http, 2)

    bot.run(main)
    bot.run(main, start=20)
    assert server.count(429) == 1
    assert server.times()[-1] == pytest.approx(60, abs=1)


def test_window_after_a_second_login():
    """In the same loop the client still knows that no request is left."""
    server = Server(2, 60)
    bot = Restarted(server)

    async def main(http):
        await send(http, 2)
        await bot.login()
        await send(http)
        assert now() == pytest.approx(60, abs=1)

    bot.run(main)
    assert server.count(429) == 0


def test_requests_of_the_last_loop_are_gone():
    """The last loop ends with requests that wait and that are on their way. The next one starts with every token."""
    server = Server(2, 5)
    bot = Restarted(server)

    async def first(http):
        await send(http)
        await asyncio.sleep(10)
        start(outcome(send(http, 3)))
        await asyncio.sleep(0.05)
        assert http._buckets['H:1'].outgoing == 2

    async def second(http):
        await send(http, 2)
        assert now() < 101

    bot.run(first)
    bot.run(second, start=100)
    assert server.count(429) == 0


# -- LimitHeaderLost


@pytest.mark.parametrize('how', ['cancelled', 'connection lost'])
@fake_clock
async def test_body_never_arrives(how):
    """The headers say "0 left". That counts even if the body doesn't arrive."""

    server = Server(1)
    http = client(server, [Trip(body=100 if how == 'cancelled' else 0)])
    if how == 'connection lost':
        with patch('discord.http.json_or_text', side_effect=OSError('connection lost')):
            assert await outcome(send(http)) == 'OSError'
    else:
        assert await outcome(asyncio.wait_for(send(http), 0.5)) == 'TimeoutError'
    await send(http)
    assert server.count(429) == 0


@fake_clock
async def test_429_says_that_the_bucket_is_empty():
    """Another program has used it up. After one 429 that says so, the others wait."""
    server = Server()
    http = client(server, then=Trip(there=0.1))
    await send(http)
    await asyncio.sleep(1)
    server.others(4)
    await asyncio.gather(send(http), send(http, 2, at=2))
    assert server.count(429) == 1


@pytest.mark.parametrize('is_global, when', [(False, 1), (True, 5)])
@fake_clock
async def test_429_with_two_times(is_global, when):
    """The body says 1 s, and the headers 5 s. After a global 429 wait for both. Else one request is free after 1 s."""
    server = Server()
    await send(client(server, [Trip(reply=refusal(1, 0, 5, is_global=is_global))]))
    assert server.times(None) == close(0, when)


@fake_clock
async def test_another_limit_that_lasts_longer():
    """A 429 says "0 left, resets in 2 s", but also "retry after 8 s". Only that request waits for 8 s."""
    server = Server()
    http = client(server, [Trip(reply=refusal(8, 0, 2))])
    await asyncio.gather(send(http, name='a'), send(http, name='b'))
    assert server.names() == [(0, 'a'), (2, 'b'), (8, 'a')]


@fake_clock
async def test_global_429_for_an_empty_bucket_and_the_maximum():
    """The maximum is 30 s, and the bucket is empty for 100 s. A global limit never raises."""
    server = Server()
    http = client(server, [Trip(reply=refusal(2, 0, 100, is_global=True))], maximum=30)
    assert await outcome(send(http)) == 'ok'
    assert now() == pytest.approx(100, abs=0.1)


# -- RetryBeforeReset


@fake_clock
async def test_502_for_an_empty_bucket():
    """It says "0 left, resets in 5 s", so it isn't retried after 1 s."""
    server = Server()
    await send(client(server, [Trip(reply=answer(502, 0, 5))]))
    assert server.times(None) == close(0, 5)


@fake_clock
async def test_502_for_an_empty_bucket_and_the_maximum():
    """The same, but the reset is in 600 s and the maximum is 30 s. Raise at once."""
    server = Server()
    assert await outcome(send(client(server, [Trip(reply=answer(502, 0, 600))], maximum=30))) == 'RateLimited'
    assert (now(), len(server.requests)) == (0, 1)


# -- 429s that name another bucket


@pytest.mark.parametrize('left', [0, 3])
@fake_clock
async def test_429_that_names_another_bucket(left):
    """A second limit of the route has its own bucket. The usual bucket stays, with its hash and its tokens."""
    server = Server()
    http = client(server, [Trip(), Trip(reply=refusal(2, left, 8, limit=4, bucket='OTHER'))])
    await send(http)
    bucket = http._buckets['H:1']
    refused = start(send(http))
    await asyncio.sleep(1)
    assert http._bucket_hashes == {route().key: 'H'}
    assert http._buckets == {'H:1': bucket}
    assert (bucket.limit, bucket.remaining, bucket.outgoing) == (5, 3, 1)
    await send(http, 3)  # the other limit doesn't stop them
    assert now() == pytest.approx(1, abs=0.01)
    await refused
    assert server.times()[-1] == pytest.approx(2, abs=0.01)


@fake_clock
async def test_429_that_names_the_first_bucket():
    """Nobody knows the bucket of the route yet, so the one that the 429 names is the best guess."""
    server = Server()
    http = client(server, [Trip(reply=refusal(1, 0, 5))])
    await send(http)
    assert http._bucket_hashes == {route().key: 'H'}
    assert server.times(None) == close(0, 1)


@fake_clock
async def test_429_that_names_a_bucket_of_another_route():
    """A route moves to the bucket of another route, and a 429 is the first reply to say so."""
    server = Server()
    trips = [Trip(), Trip(reply=answer(200, 0, 5, bucket='NEW')), Trip(reply=refusal(4, 0, 4, bucket='NEW'))]
    http = client(server, trips, Trip(reply=answer(200, 4, 5, bucket='NEW')))
    await send(http)
    await send(http, kind=PINS)
    call = start(send(http))
    await asyncio.sleep(1)  # it was refused, and waits
    assert set(http._bucket_hashes.values()) == {'NEW'}
    await call
    assert list(http._buckets) == ['NEW:1']
    assert server.times(None) == close(0, 0, 0, 5)


@fake_clock
async def test_success_that_names_another_bucket():
    """That is a new hash, and not a second limit."""
    http = client(Server(), [Trip(), Trip(reply=answer(200, 4, 5, bucket='NEW'))])
    for _ in range(2):
        await send(http)
    assert http._bucket_hashes == {route().key: 'NEW'}
    assert list(http._buckets) == ['NEW:1']


# -- The order after a 429


@fake_clock
async def test_refused_requests_go_first():
    """a, b and c get a 429. When the window ends, a asks alone. The others follow, and then those that were never sent."""
    server = Server(3)
    http = client(server, then=Trip(back=0.1))
    await learn(http)
    begin = now()
    server.others(3)
    await asyncio.gather(*(send(http, name=name) for name in 'abcde'))
    names = [(round(when - begin, 1), name) for when, name in server.names() if name in 'abcde']
    assert names == [*[(0, name) for name in 'abc'], (5.1, 'a'), (5.2, 'b'), (5.2, 'c'), (10.2, 'd'), (10.2, 'e')]


@fake_clock
async def test_more_refusals_go_first():
    http = client(Server())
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
        tasks = [start(use(*user)) for user in users]
        await asyncio.sleep(1)
    await asyncio.gather(*tasks)
    assert order == ['three times', 'twice', 'once', 'new', 'last']


@pytest.mark.parametrize('what', ['slow', 'cancelled'])
@fake_clock
async def test_nobody_waits_long_for_the_one_that_asks(what):
    """a asks what is left in the new window. Its reply takes 100 s, or it is cancelled. The others go after 1 s."""
    server = Server(3)
    http = client(server)
    await learn(http)
    begin = now()
    server.others(3)
    change_trips(http, server, [Trip()], Trip(back=100))
    first = start(outcome(send(http, name='a')))
    rest = start(send(http, 2, at=begin + 1))
    await asyncio.sleep(5.5)
    if what == 'cancelled':
        first.cancel()
    await asyncio.sleep(1)
    assert [when - begin for when in server.times()[-3:]] == close(5, 6, 6)
    await asyncio.gather(first, rest)


@fake_clock
async def test_new_request_waits_for_the_one_that_asks():
    """a asks at 5.1 s, and its reply arrives at 5.2 s. b is called in between."""
    server = Server(3)
    http = client(server, then=Trip(back=0.1))
    await learn(http)
    begin = now()
    server.others(3)
    await asyncio.gather(send(http), send(http, at=begin + 5.15))
    assert [when - begin for when in server.times()[-2:]] == close(5.1, 5.2)


@fake_clock
async def test_the_one_that_asks_is_cancelled():
    """The bucket allows one request per window. a asks and is cancelled, and b goes at once."""
    server = Server(1)
    http = client(server, [Trip()], Trip(there=100))
    server.others()
    first, second = start(outcome(send(http))), start(outcome(send(http)))
    await asyncio.sleep(5.5)
    first.cancel()
    await asyncio.sleep(0.01)
    assert http._buckets['H:1'].outgoing == 1
    second.cancel()


@fake_clock
async def test_last_refusal():
    """The request a has used up its tries. It leaves the first place in the next window to b."""
    server = Server()
    http = client(server, [Trip(reply=refusal(5, 0, 5))] * 5)
    results = asyncio.gather(outcome(send(http, name='a')), outcome(send(http, name='b')))
    assert await results == ['HTTPException', 'ok']
    assert [(round(when), name) for when, name in server.names()] == [*[(i * 5, 'a') for i in range(5)], (25, 'b')]
    assert http._buckets['H:1'].outgoing == 0


@pytest.mark.parametrize('window, result, sent', [(20, 'ok', [0, 20]), (40, 'RateLimited', [0])])
@fake_clock
async def test_refused_request_and_the_maximum(window, result, sent):
    """The maximum is 30 s. A refused request waits for 20 s, but not for 40 s."""
    server = Server()
    http = client(server, [Trip(reply=refusal(window, 0, window))], maximum=30)
    assert await outcome(send(http)) == result
    assert server.times(None) == close(*sent)
    assert http._buckets['H:1'].outgoing == 0


@fake_clock
async def test_refused_request_is_cancelled():
    """It waits for the next window and gives up. Nothing is left of it, and the next request goes on time."""
    server = Server()
    server.others(5)
    http = client(server)
    assert await outcome(asyncio.wait_for(send(http), 1)) == 'TimeoutError'
    assert now() == pytest.approx(1)
    await send(http)
    assert server.times()[-1] == pytest.approx(5, abs=0.02)
    await asyncio.sleep(1000)
    assert http._buckets['H:1'].is_inactive()


@fake_clock
async def test_refused_request_and_a_second_bucket():
    """The route changes back and forth between two buckets. The window of the other one ends first. That is no reason to go."""
    server = Server()
    http = client(server)
    await learn(http)
    begin = now()
    trips = [Trip(back=0.1, reply=refusal(4, 0, 4)), Trip(back=0.2, reply=answer(200, 4, 1, bucket='OTHER'))]
    change_trips(http, server, trips)
    await send(http, 2)
    assert [when - begin for when in server.times(None)[-3:]] == close(0, 0, 4)


@fake_clock
async def test_slow_body_of_a_429():
    """The body arrives after the window. It says nothing about the next one: b still asks alone."""
    server = Server(3)
    http = client(server, then=Trip(back=0.5))
    await learn(http)
    begin = now()
    server.others(3)
    change_trips(http, server, [Trip(back=0.5, body=5.2)], Trip(back=0.5))
    tasks = [start(send(http, name=name)) for name in 'a']
    await asyncio.sleep(1)
    await asyncio.gather(*tasks, *(send(http, name=name) for name in 'bcd'))
    sent = [(round(when - begin, 1), name) for when, name in server.names() if name in 'abcd']
    assert sent[:3] == [(0, 'a'), (5.5, 'b'), (6, 'a')]
    assert server.count(429) == 1


def shaky(seed: Any, lowest: float, highest: float) -> Iterable[Trip]:
    rnd = random.Random(seed)
    while True:
        yield Trip(there=rnd.uniform(lowest, highest), back=rnd.uniform(lowest, highest))


@pytest.mark.parametrize(
    'programs, lowest, highest, calls, limit',
    [(2, 0.02, 0.06, 30, 5), (3, 0.02, 0.06, 12, 5), (3, 0.05, 0.3, 12, 5), (4, 0.02, 0.06, 12, 5), (2, 0.02, 0.022, 12, 1)],
)
def test_several_programs(programs, lowest, highest, calls, limit):
    """Each limiter hands out the whole bucket, so there are 429s. But every call gets through within five tries."""

    async def main(seed):
        server = Server(limit)
        clients = [client(server, shaky(f'{seed} {i}', lowest, highest)) for i in range(programs)]
        results = await asyncio.gather(*(outcome(send(http)) for http in clients for _ in range(calls)))
        assert collections.Counter(results) == {'ok': programs * calls}

    for seed in range(8):
        clock.run(main(seed), patch_time=False)


@fake_clock
async def test_new_requests_get_their_turn():
    """Two programs use one bucket all the time. Nobody waits much longer than the bucket is overloaded."""
    server = Server()
    clients = [client(server, shaky(i, 0.02, 0.06)) for i in range(2)]
    rnd = random.Random(1)

    async def call(http, at):
        await send(http, at=at)
        return now() - at

    # 0.8 requests per second for 500 s. The bucket allows 1.
    waited = await asyncio.gather(*(call(rnd.choice(clients), rnd.uniform(0, 500)) for _ in range(400)))
    assert max(waited) < 40


# -- StaleReset: replies that arrive after the window


@pytest.mark.parametrize('has_reset', [True, False], ids=['with X-RateLimit-Reset', 'without'])
@fake_clock
async def test_late_reply_does_not_end_the_next_window(has_reset):
    """It was answered at 4 s with "1 s left", and arrives at 6 s. The next window lasts from 5.5 s to 10.5 s."""
    server = Server(2)
    change = None if has_reset else lambda headers: headers.pop('X-RateLimit-Reset')
    http = client(server, [Trip(change=change), Trip(back=2, change=change)], Trip(change=change))
    await asyncio.gather(send(http), send(http, at=4), send(http, at=5.5), send(http, 2, at=7.1))
    assert server.count(429) == 0


@fake_clock
async def test_late_reply_does_not_use_up_the_next_window():
    """It says "0 left" about the last window. The current one has tokens."""
    server = Server(3)
    http = client(server, [Trip(), Trip(), Trip(back=2.5)])
    await asyncio.gather(send(http, 2), send(http, at=4), send(http, at=6), send(http, at=6.6))
    assert server.times() == close(0, 0, 4, 6, 6.6)


@fake_clock
async def test_late_reply_of_a_window_that_is_over():
    """It says "0 left for 3 s", but it took 4 s to arrive. The timer has ended that window already."""
    server = Server(2)
    http = client(server, [Trip(), Trip(back=4)])
    await asyncio.gather(send(http), send(http, at=2))
    await send(http)
    assert now() == pytest.approx(6, abs=0.02)


@pytest.mark.parametrize('others', [1, 2], ids=['a token is left', 'none is left'])
@fake_clock
async def test_retry_after_a_late_reply(others):
    """A 502 says "0 left" about the last window. Its retry waits for the backoff, not for the end of the current window."""
    server = Server(3)
    http = client(server, [Trip(), Trip(), Trip(back=3, status=502)])
    await asyncio.gather(send(http, 2), send(http, at=4), send(http, others, at=6))
    assert server.times(None) == close(0, 0, 4, *[6] * others, 8)


@fake_clock
async def test_token_of_a_late_reply_is_free():
    """The late reply shows that Discord counted the request in the last window. The token kept for it can be used at once."""
    server = Server()
    http = client(server, [Trip(back=0.02), Trip(back=2)], Trip(back=0.02))
    await asyncio.gather(send(http), send(http, at=4), send(http, 5, at=5.1))
    assert server.times()[-1] == pytest.approx(6, abs=0.1)
    await send(http)
    assert now() > 10
    assert server.count(429) == 0


@fake_clock
async def test_token_of_a_late_reply_is_not_counted_twice():
    """The replies of this window already say that fewer tokens are left than we know of. Then none is free."""
    server = Server()
    http = client(server, [Trip(back=0.02), Trip(back=2), Trip(back=1)], Trip(back=0.02))
    await send(http)
    late, lost = start(send(http, at=4)), start(outcome(send(http, at=5.1)))
    await asyncio.sleep(5.2 - now())
    lost.cancel()  # Discord has counted it in the new window
    await send(http)
    await late
    await send(http, 5)
    assert server.count(429) == 0


@fake_clock
async def test_late_reply_and_another_program():
    """In the new window, 2 requests of the other program and 3 of ours use the bucket up. The late reply frees no token."""
    server = Server()
    http = client(server, [Trip(), Trip(back=2), Trip()], Trip(back=1))
    calls = asyncio.gather(send(http), send(http, at=4), send(http, at=5.1), send(http, 2, at=5.2), send(http, at=5.3))
    await asyncio.sleep(5.05)
    server.others(2)
    await calls
    assert server.count(429) == 0


@fake_clock
async def test_late_reply_and_then_a_lost_one():
    """A 502 of the last window is retried in this one, and lost. Discord may have counted it, so no token is free."""
    server = Server(3)
    http = client(server, [Trip(), Trip(back=2, status=502), Trip(), Trip(lost=True)], Trip(back=0.1))
    await send(http)
    late = start(outcome(send(http, at=4)))
    await send(http, at=5.5)
    assert await late == 'OSError'
    await send(http, 2)
    assert server.count(429) == 0


@fake_clock
async def test_token_of_a_late_reply_before_our_timer():
    """The next window was noticed before our timer. A late reply of the last one gives a token back."""
    server = Server()
    http = client(server, [Trip(back=1)] * 3 + [Trip(back=1.4)], Trip(back=0.05))
    calls = {0: 1, 1.1: 2, 4: 1, 5.1: 1, 5.5: 4}
    await asyncio.gather(*(send(http, count, at=at) for at, count in calls.items()))
    assert server.times() == close(*(at for at, count in calls.items() for _ in range(count)))


@fake_clock
async def test_token_of_a_late_reply_before_the_first_reply_of_the_window():
    """The timer has fired, and no reply has come since. The late reply still gives a token back."""
    server = Server()
    fast, slow = Trip(back=0.02), Trip(back=2)
    http = client(server, [fast, slow, fast, fast, fast], slow)
    await asyncio.gather(send(http), send(http, at=4), send(http, 3, at=4.1), send(http, 3, at=5.1), send(http, 2, at=6.1))
    assert server.times()[5:] == close(5.1, 5.1, 5.1, 6.1, 6.1)


@fake_clock
async def test_window_changes_while_the_body_is_read():
    """A 502 says "0 left". When its body arrives, that window is over and the next one is used up. Wait for the backoff."""
    server = Server(2)
    http = client(server, [Trip(), Trip(body=6, status=502)])
    await asyncio.gather(send(http, 2), send(http, at=5.5))
    assert server.times(None) == close(0, 0, 5.5, 7)


@fake_clock
async def test_token_of_a_refused_request():
    """The body of a 429 arrives in the next window. Discord didn't count the request, so all 5 tokens are free."""
    server = Server()
    http = client(server)
    await learn(http)
    begin = now()
    server.others(5)
    change_trips(http, server, [Trip(body=8)])
    await asyncio.gather(send(http), send(http, 4, at=begin + 6))
    assert [when - begin for when in server.times()[-5:]] == close(6, 6, 6, 6, 8)


@fake_clock
async def test_cancelled_after_a_late_502():
    """It is about the last window, so its token is free in this one, also if the request is cancelled before its retry."""
    server = Server(2)
    http = client(server, [Trip(), Trip(back=6, status=502)])
    await send(http)
    late = start(outcome(send(http)))
    await send(http, at=5.5)
    await asyncio.sleep(1)
    late.cancel()
    await send(http)
    assert now() < 7
    assert server.count(429) == 0


@fake_clock
async def test_cancelled_after_a_502():
    """Two requests reach Discord in the next window. It counts the first one, which gets a 502 and is cancelled, and the
    other one is slow. So only 3 of 5 tokens are left."""
    server = Server()
    http = client(server, [Trip(), Trip(there=0.2, status=502), Trip(there=3)])
    await send(http)
    broken, slow = start(outcome(send(http, at=4.9))), start(send(http, at=4.9))
    await asyncio.sleep(5.4 - now())
    broken.cancel()
    await asyncio.gather(slow, send(http, 4))
    assert server.count(429) == 0


# -- Where the next window begins


@fake_clock
async def test_next_window_is_noticed_before_our_timer():
    """Discord's window ends at 5 s and our timer fires at 6 s, because the replies were slow. At 5.1 s, all are free."""
    server = Server()
    http = client(server, [Trip(back=1)] * 4, Trip(back=0.05))
    await asyncio.gather(send(http), send(http, 3, at=1.1), send(http, at=5.1), send(http, 9, at=5.2))
    assert server.times() == close(0, *[1.1] * 3, 5.1, *[5.2] * 4, *[10.1] * 5, by=0.1)
    assert server.count(429) == 0


@fake_clock
async def test_late_reply_after_the_next_window_was_noticed():
    server = Server()
    http = client(server, [Trip(back=1), Trip(back=0.9)], Trip(back=0.05))
    # The late one is counted at 4.8 s and arrives at 5.7 s
    await asyncio.gather(send(http), send(http, at=4.8), send(http, at=5.1), send(http, 9, at=5.8))
    assert server.count(429) == 0
    assert server.times()[3:7] == close(*[5.8] * 4)


@fake_clock
async def test_one_slow_reply_delays_nobody():
    """The first reply of the window is fast, the second one takes 3 s. The window still ends after 5 s."""
    server = Server(2)
    await send(client(server, [Trip(), Trip(back=3)]), 3)
    assert server.times() == close(0, 0, 5)


@fake_clock
async def test_sent_before_our_timer_and_counted_in_the_next_window():
    """Discord's window ends at 5.01 s, and our timer fires at 5.07 s. The rounded times of the reply begin too early."""
    server = Server()
    odd = Trip(there=0.01, back=0.1, change=lambda headers: shift(headers, reset=-0.002))
    http = client(server, [Trip(there=0.01, back=0.05), odd], Trip(there=0.01, back=0.05))
    await asyncio.gather(send(http), send(http, at=5.001), send(http, 9, at=5.2))
    assert server.count(429) == 0
    assert server.times()[2:6] == close(*[5.21] * 4)


@fake_clock
async def test_next_window_with_rounded_times():
    """A window begins when the last one ends, but its rounded times seem to begin 1 ms earlier. It is a window of its own."""
    server = Server()
    http = client(server, [Trip(), Trip(change=lambda headers: shift(headers, reset=-0.001))])
    await send(http)
    await send(http, at=5)
    bucket = http._buckets['H:1']
    assert bucket.expires == pytest.approx(10, abs=0.01)
    assert (bucket.remaining, bucket._is_unsure, bucket._step) == (4, False, 0)


@pytest.mark.parametrize('digits', [3, 0], ids=['milliseconds', 'whole seconds'])
@fake_clock
async def test_window_that_begins_when_the_last_one_ends(digits):
    """Rounded times can make the first reply of a window look older than the end of the last one. It still counts."""
    server = Server(2)

    def early(headers):
        reset = float(headers['X-RateLimit-Reset'])
        headers['X-RateLimit-Reset'] = str(math.floor(reset) if digits == 0 else reset - 0.001)

    def late(headers):
        if digits == 0:
            headers['X-RateLimit-Reset'] = str(math.ceil(float(headers['X-RateLimit-Reset'])))

    http = client(server, [Trip(change=late), Trip(change=late), Trip(there=0.0 if digits else 0.3, change=early)])
    await asyncio.sleep(0.1)
    for _ in range(5):
        await send(http)
    assert server.count(429) == 0
    assert server.times()[4] - server.times()[2] == pytest.approx(5, abs=0.1)


@fake_clock
async def test_late_reply_of_the_last_window_with_rounded_times():
    """This window seems to begin 1 ms before the last one ended. A late "0 left" of the last one is still late."""
    server = Server(3)
    odd = Trip(change=lambda headers: shift(headers, reset=-0.003))
    http = client(server, [Trip(), Trip(), Trip(back=2), odd], Trip(back=0.1))
    await asyncio.gather(send(http, 2), send(http, at=4), send(http, at=5.002))
    assert server.times()[3] < 5.02
    await send(http, 2)
    assert server.times()[4:] == close(6, 6)  # nobody has to ask first


# -- Wrong and missing times


def shift(headers: Any, reset: float = 0, after: float = 0) -> None:
    headers['X-RateLimit-Reset'] = str(float(headers['X-RateLimit-Reset']) + reset)
    headers['X-RateLimit-Reset-After'] = str(float(headers['X-RateLimit-Reset-After']) + after)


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
@fake_clock
async def test_one_wrong_reply(wrong, number):
    """Later replies are right, so nothing changes: 5 requests every 5 s and no 429."""
    server = Server()
    usual, odd = Trip(0.01, 0.01), Trip(0.01, 0.01, change=lambda headers: shift(headers, **wrong))
    http = client(server, [usual] * (number - 1) + [odd], usual)
    for _ in range(4):
        await send(http)
    await send(http, 26)
    assert now() < 26
    assert server.count(429) == 0


@pytest.mark.parametrize('wrong', WRONG.values(), ids=WRONG)
@fake_clock
async def test_one_wrong_reply_in_a_burst(wrong):
    """The wrong reply is the first of 5 that are on their way together. At most that window gets 429s."""
    server = Server()
    trips = [Trip(0.01, 0.01 * (1 + i % 5)) for i in range(1, 32)]
    trips[5].change = lambda headers: shift(headers, **wrong)
    http = client(server, trips, Trip(0.01, 0.01))
    await asyncio.gather(send(http), send(http, 30, at=6))
    assert now() < 38
    assert [when for when in server.times(429) if when > 12] == []


@fake_clock
async def test_wrong_end_is_forgotten_in_the_next_window():
    """In the first window, the replies name different ends. After the second one, all 5 are sent at once again."""
    server = Server()
    http = client(server, [Trip(back=1), Trip(back=1, change=lambda headers: shift(headers, 3, 3))], Trip(back=0.05))
    await asyncio.gather(send(http), send(http, at=1.1), send(http, at=5.1), send(http, 5, at=11))
    assert server.times() == close(0, 1.1, 5.1, *[11] * 5)


@pytest.mark.parametrize('ends', [(1, 5), (5, 1)], ids=['later', 'earlier'])
@pytest.mark.parametrize('right', [1, 5])
@fake_clock
async def test_two_ends_of_one_window(ends, right):
    """Two replies of one window name different ends, and one is wrong. At the earlier one, a single request asks."""
    server = Server(3)
    http = client(server)
    await learn(http)
    begin = now()
    # Discord's own window
    server.use(Bucket('H', 3, right, fixed=True, identity='new'))
    wrong = [{'reset': end - right, 'after': end - right} for end in ends]
    trips = [Trip(back=0.05)]
    trips += [Trip(back=delay, change=lambda headers, w=w: shift(headers, **w)) for delay, w in zip((0.1, 0.2), wrong)]
    change_trips(http, server, trips, Trip(back=0.1))
    await send(http, 6)
    sent = [when - begin for when in server.times(None) if when >= begin]
    assert [when for when in sent if when < right - 0.01] == close(*[0, 0, 0, 1][: 4 if right == 5 else 3], by=0.3)
    assert now() - begin == pytest.approx(right, abs=0.6)


@fake_clock
async def test_ends_that_differ_a_little():
    """They differ by less than a request takes. Then it is faster to wait for the later one than to ask."""
    server = Server()
    usual = Trip(0.05, 0.05)
    odd = Trip(0.05, 0.05, change=lambda headers: shift(headers, -0.03, -0.03))
    http = client(server, [odd if i % 5 == 1 else usual for i in range(30)])
    await send(http)
    await send(http, 29)
    assert server.count(429) == 0
    assert server.times()[5::5] == close(*server.times()[9::5], by=0.01)


@fake_clock
async def test_replies_without_times():
    """Only the first reply says when the window ends. The others don't change that."""
    server = Server()

    def remove(headers):
        del headers['X-RateLimit-Reset'], headers['X-RateLimit-Reset-After']

    http = client(server, [Trip(back=0.02), *[Trip(back=0.02, change=remove)] * 4], Trip(back=0.02))
    for _ in range(5):
        await send(http)
    await send(http, 5)
    assert server.count(429) == 0


@fake_clock
async def test_slow_reply_after_one_without_times():
    """One reply of the window has no Reset header. The window is still the known one, and a slow reply delays nobody."""
    server = Server(3)
    odd = Trip(back=0.1, change=lambda headers: headers.pop('X-RateLimit-Reset'))
    http = client(server, [Trip(), odd, Trip(back=3)])
    await asyncio.gather(send(http), send(http, 2, at=0.1), send(http, at=4))
    assert server.times() == close(0, 0.1, 0.1, 5, by=0.15)


@fake_clock
async def test_window_without_times():
    """The first reply of a window has no Reset header. A late reply of the last window doesn't end this one."""
    server = Server(3)
    odd = Trip(change=lambda headers: headers.pop('X-RateLimit-Reset'))
    http = client(server, [Trip(), Trip(), Trip(back=2), odd])
    await asyncio.gather(send(http, 2), send(http, at=4), send(http, at=5.5), send(http, 3, at=6.5))
    assert server.count(429) == 0


@fake_clock
async def test_no_reset_header_and_a_wrong_reset_after():
    """Discord's clock is never named, and one reply has an absurd time. The next request was answered later: it is right."""
    server = Server()

    def usual(headers):
        del headers['X-RateLimit-Reset']

    def odd(headers):
        usual(headers)
        headers['X-RateLimit-Reset-After'] = str(YEARS)

    http = client(server, [Trip(back=0.02, change=usual), Trip(back=0.02, change=odd)], Trip(back=0.02, change=usual))
    for _ in range(12):
        await send(http)
    assert now() < 11
    assert server.count(429) == 0


@fake_clock
async def test_reset_header_is_text():
    http = client(Server(), then=Trip(change=lambda headers: headers.update({'X-RateLimit-Reset': 'soon'})))
    assert await outcome(send(http)) == 'ok'


@fake_clock
async def test_lowest_number_counts():
    """Another program shares the window. The reply that says "0 left" overtakes the one that says "2 left"."""
    server = Server(3)
    http = client(server, [Trip(), Trip(back=8), Trip(back=1), Trip(back=0.1)])
    # The second reply is about the first window, and arrives at 8 s
    calls = asyncio.gather(send(http), send(http, at=0), send(http, at=5.5), send(http, at=5.6))
    await asyncio.sleep(5.55)
    server.others()
    await calls
    await send(http)
    assert server.count(429) == 0


@fake_clock
async def test_hash_that_changes_with_every_reply():
    """The hash says nothing here, but the times do: it is one bucket, and its tokens are not forgotten."""
    server = Server()

    def rename(name):
        return lambda headers: headers.update({'X-RateLimit-Bucket': name})

    http = client(server, [Trip(back=0.03 * (1 + i % 3), change=rename('AB'[i % 2])) for i in range(30)])
    await send(http, 30)
    assert server.count(429) == 0


@fake_clock
async def test_route_moves_to_a_bucket_that_has_tokens():
    """3 of 5 tokens are used when the route gets another bucket. That one has all of its tokens."""
    server = Server()
    http = client(server, then=Trip(back=0.02))
    await send(http, 3)
    server.use(Bucket('NEW', 5, 5, fixed=True))
    await asyncio.gather(send(http, at=1), send(http, 4, at=1.1))
    assert server.times()[3:] == close(1, *[1.1] * 4)


# -- Buckets that count by steps. One request is free after each step, and every request moves the end by one step.


BOTH = pytest.mark.parametrize('steps', [False, True], ids=['window', 'steps'])


@BOTH
@fake_clock
async def test_twelve_at_once(steps):
    """One request finds the bucket. Then as many go as are free, and each other one as soon as Discord accepts it."""
    server = Server(steps=steps)
    await send(client(server, then=Trip(back=0.05)), 12)
    assert server.times() == close(*[0] * 5, *([1, 2, 3, 4, 5, 6, 7] if steps else [5] * 5 + [10] * 2), by=0.2)
    assert server.count(429) == 0


@BOTH
@pytest.mark.parametrize('delays', [[0.1, 1.9, 0.1, 0.7, 0.3], [0.1, 0.1, 0.4, 0.9, 1.6]], ids=['mixed', 'in order'])
@fake_clock
async def test_replies_that_overtake_each_other(steps, delays):
    """`Remaining` and `Reset` arrive in a mixed order. No request is sent before Discord accepts it."""
    server = Server(steps=steps)
    await send(client(server, [Trip(back=delay) for delay in delays * 4]), 20)
    assert server.count(429) == 0
    assert now() < (18 if steps else 18.5)


@fake_clock
async def test_latest_end_counts():
    """The replies name ends that are far apart. All of them are right, and the window ends at the last one."""
    http = client(Server(steps=True), [Trip(back=delay) for delay in (0.05, 0.4, 0.3, 0.2, 0.1)])
    await send(http, 5)
    bucket = http._buckets['H:1']
    assert bucket.expires == pytest.approx(5, abs=0.2)
    assert not bucket._is_unsure
    assert bucket._step == pytest.approx(1, abs=0.1)


@fake_clock
async def test_reply_that_shows_the_steps():
    """Its headers show that requests are free since then, so one that waits goes at once. The body takes longer."""
    server = Server(steps=True)
    http = client(server, then=Trip(back=0.05))
    await send(http)
    await asyncio.sleep(50)
    begin = now()
    server.others(4)
    change_trips(http, server, [Trip(0, 0.05, 0), Trip(2, 1.5, 5)], Trip(back=0.05))
    both = start(send(http, 2))
    await send(http, at=begin + 3)
    assert server.times()[-1] - begin == pytest.approx(3.5, abs=0.05)
    await both


@fake_clock
async def test_step_is_never_too_long():
    """The known step comes from rounded times. It is at most a bit short, so requests wait a bit longer."""
    server = Server(6, 5, steps=True)  # GET pins: 0.833 s
    await send(client(server, then=Trip(back=0.05)), 40)
    assert server.count(429) == 0
    assert now() < 34 * 5 / 6 + 0.5


@fake_clock
async def test_step_gets_more_exact():
    """Two requests in a bucket that wasn't quite free show a step of 0.7 s. The next reply knows better: it is 1 s."""
    server = Server(steps=True)
    http = client(server, then=Trip(back=0.05))
    await send(http)
    await asyncio.sleep(50)
    server.others(5)
    await asyncio.sleep(4.9)
    await send(http, 2)
    assert http._buckets['H:1']._step == pytest.approx(0.7, abs=0.02)
    await asyncio.sleep(50)
    begin = now()
    await send(http, 6)
    assert now() - begin == pytest.approx(1, abs=0.2)
    assert server.count(429) == 0


@fake_clock
async def test_step_in_rounded_times():
    """The ends are 1.0009 s apart, but the times in the headers are cut off to milliseconds."""

    def reply(left, reset, reset_after):
        times = {'X-RateLimit-Reset': reset, 'X-RateLimit-Reset-After': reset_after}
        return Trip(back=0.05, change=lambda headers: headers.update(times), reply=answer(200, left, 0))

    replies = [reply(4, '101.000', '1.001'), reply(4, '201.001', '1.001'), reply(3, '202.001', '2.001')]
    http = client(Server(), replies)
    await send(http)
    await asyncio.sleep(50)
    await send(http, 2)
    assert http._buckets['H:1']._step == pytest.approx(1.001, abs=0.001)


@fake_clock
async def test_nothing_is_used():
    """A reply says that all requests are free, although it needed one itself. There is no step to learn."""
    http = client(Server(), [Trip(reply=answer(200, left, 3)) for left in (5, 5, 4)])
    for _ in range(3):
        await send(http)
    assert http._buckets['H:1']._step == 0


@fake_clock
async def test_requests_on_their_way_use_steps_too():
    """Five replies are slow. The requests that wait don't take the steps that these five use."""
    server = Server(steps=True)
    http = client(server, then=Trip(back=0.05))
    await learn(http)
    change_trips(http, server, [Trip(back=3)] * 5, Trip(back=0.05))
    begin = now()
    await send(http, 8)
    assert server.count(429) == 0
    assert now() - begin < 6


@fake_clock
async def test_lost_request_frees_its_step():
    """One of five requests never reaches Discord. The one that waits goes at once, not after the step."""
    server = Server(steps=True)
    http = client(server, then=Trip(back=0.05))
    await learn(http)
    change_trips(http, server, [Trip(there=0.4, reply=OSError('lost'))])
    begin = now()
    results = await asyncio.gather(*(outcome(send(http)) for _ in range(6)))
    assert results == ['OSError'] + ['ok'] * 5
    assert now() - begin == pytest.approx(0.4, abs=0.05)
    assert server.count(429) == 0


@fake_clock
async def test_error_after_the_steps_are_over():
    """The client knows the steps, and all requests are free. Then a request fails without a reply."""
    server = Server(steps=True)
    http = client(server, then=Trip(back=0.05))
    await learn(http)
    change_trips(http, server, [Trip(reply=OSError('lost'))])
    assert await outcome(send(http)) == 'OSError'


@fake_clock
async def test_window_is_no_step():
    """All tokens of a fixed window are used at once, and nothing is sent before it ends, even after a 429."""
    server = Server()
    server.others(3)
    http = client(server, then=Trip(back=0.05))
    await send(http, 6)
    assert http._buckets['H:1']._step == 0
    assert server.count(429) <= 1
    assert server.times()[5] == pytest.approx(5, abs=0.1)


@fake_clock
async def test_times_of_a_429_that_differ_a_bit():
    """The body of a 429 names 4.8 s, and its header 5 s. A step of 0.05 s would explain that, but it is a window."""
    server = Server()
    trips = [Trip(reply=refusal(4.8, 0, 5)), *(Trip(reply=answer(200, left, 5)) for left in (4, 3, 2, 1, 0))]
    http = client(server, trips)
    calls = start(send(http, 5))
    await asyncio.sleep(1)
    assert http._buckets['H:1']._step == 0
    await calls
    assert http._buckets['H:1']._step == 0
    assert server.times(None) == close(0, *[5] * 5, by=0.05)


@fake_clock
async def test_bucket_that_changes_its_kind():
    """The steps are gone. Two replies that name the same end show it."""
    server = Server(steps=True)
    http = client(server, then=Trip(back=0.05))
    await learn(http)
    assert http._buckets['H:1']._step > 0
    server.use(Bucket('H', 5, 5, fixed=True))
    begin = now()
    await send(http, 5)
    assert http._buckets['H:1']._step == 0
    await send(http)
    assert now() - begin == pytest.approx(5, abs=0.2)
    assert server.count(429) == 0


@fake_clock
async def test_two_replies_show_that_the_steps_are_gone():
    """The first one could still be about steps: 5 requests are used, for 5 s. The second one names the same end for 4."""
    server = Server(steps=True)
    http = client(server, then=Trip(back=0.05))
    await learn(http)
    server.use(Bucket('H', 5, 5, fixed=True))
    server.others(3)
    change_trips(http, server, [Trip(back=0.2)], Trip(back=0.05))
    begin = now()
    await send(http, 2)
    await send(http)
    assert now() - begin == pytest.approx(5, abs=0.2)
    assert server.count(429) == 0


@fake_clock
async def test_wrong_proof_of_steps():
    """The times of a 429 near the end of a fixed window are wrong, and seem to prove short steps. The next reply shows that
    a step can't be that short. The client forgets it, and uses all tokens at once."""
    server = Server()
    http = client(server, [Trip(0.05, 0.05, reply=refusal(0.3, 0, 0.35))], Trip(0.05, 0.05))
    await send(http, 5)
    assert now() < 1
    assert server.count(429) == 1


@fake_clock
async def test_window_that_ends_in_less_than_a_step():
    """A 429 near the end of a fixed window. `retry_after` is 0.3 s, but all are free after 0.302 s. That is no step."""
    http = client(Server(), [Trip(reply=refusal(0.3, 0, 0.302))])
    request = start(send(http))
    await asyncio.sleep(0.1)
    assert http._buckets['H:1']._step == 0
    await request


# -- Steps and 429s


@BOTH
@fake_clock
async def test_sixth_program(steps):
    """Discord refuses the sixth request with `retry_after` 0.917, while all requests are free after 4.917 s."""
    server = Server(steps=steps)
    server.others(5)
    await asyncio.sleep(0.083)
    await send(client(server))
    assert server.times(None)[5:] == close(0.083, 1 if steps else 5)


@fake_clock
async def test_refused_request_goes_alone():
    """Another program has used the bucket. One request goes at the next step. The others wait until all are free."""
    server = Server(steps=True)
    http = client(server)
    for _ in range(2):  # it works more than once
        begin = now()
        server.others(5)
        await send(http, 4)
        assert [when - begin for when in server.times()[-4:]] == close(1, 6, 6, 6, by=0.05)
        await asyncio.sleep(50)
        await learn(http)
    assert server.count(429) == 5  # the second time, all 4 are sent before they know


@fake_clock
async def test_two_refused_requests():
    """One goes at the next step, and the other one doesn't race it."""
    server = Server(steps=True)
    http = client(server, then=Trip(back=0.05))
    await learn(http)
    begin = now()
    server.others(5)
    await send(http, 2)
    assert [when - begin for when in server.times(429)] == close(0, 0)
    assert [when - begin for when in server.times()[-2:]] == close(1, 6, by=0.1)


@fake_clock
async def test_refused_twice():
    """Another program takes every step. After the second 429 the request waits until all are free, so it uses few tries."""
    server = Server(steps=True)
    server.others(5)

    async def others():
        for second in (1, 2, 3):
            await asyncio.sleep(second - now())
            server.others()

    task = start(others())
    await asyncio.sleep(0)
    await send(client(server))
    await task
    assert server.times(429) == close(0, 1)
    assert now() == pytest.approx(6, abs=0.02)  # what the second 429 named


@fake_clock
async def test_steps_again_after_a_window_without_429():
    """Nobody else uses the bucket any more. From the second window on, requests go as soon as they are free."""
    server = Server(steps=True)
    server.others(5)
    http = client(server, then=Trip(back=0.05))
    await send(http)
    await asyncio.sleep(50)
    await learn(http)
    begin = now()
    await send(http, 9)
    assert now() - begin == pytest.approx(4, abs=0.2)
    assert server.count(429) == 1


@fake_clock
async def test_shortest_retry_after():
    """Discord names at least 0.3 s, even if one request is free earlier."""
    server = Server(1, 0.25, steps=True)  # reactions
    server.others()
    await asyncio.sleep(0.1)
    await send(client(server))
    assert server.times()[-1] == pytest.approx(0.4, abs=0.02)


@fake_clock
async def test_shortest_retry_after_of_short_steps():
    """One request is free after 0.05 s, and Discord says 0.3 s. That is still before all of them are free."""
    server = Server(5, 1.25, steps=True)
    server.others(5)
    await asyncio.sleep(0.2)
    http = client(server)
    await send(http, 3)
    assert server.times()[5:] == close(0.5, 1.5, 1.5, by=0.05)
    assert 0 < http._buckets['H:1']._step <= 0.25


@fake_clock
async def test_rounded_retry_after():
    """6 requests per 5 s: a step lasts 0.8333 s, and Discord rounds that up."""
    server = Server(6, 5)
    await send(client(server, [Trip(reply=refusal(0.834, 0, 5, limit=6))]))
    assert server.times(None) == close(0, 0.834, by=0.01)


@fake_clock
async def test_cancelled_refused_request():
    """The refused request is cancelled while it waits for the next step. The others still wait until all are free."""
    server = Server(steps=True)
    server.others(5)
    http = client(server)
    tasks = [start(outcome(send(http))) for _ in range(3)]
    await asyncio.sleep(0.5)
    assert http._buckets['H:1']._step == pytest.approx(1, abs=0.01)  # the body of the 429 has shown it
    tasks[0].cancel()
    await asyncio.gather(*tasks)
    assert server.times()[5:] == close(5, 5, by=0.05)
    assert server.count(429) == 1
    await asyncio.sleep(1000)
    assert http._buckets['H:1'].is_inactive()
    begin = now()
    server.others(5)
    await send(http)  # the next one can do the same
    assert now() - begin == pytest.approx(1, abs=0.05)


@fake_clock
async def test_one_request_is_all_requests():
    """The body of a 429 names a bit less than its headers. In a bucket for a single request that can't be a step."""
    server = Server()
    await send(client(server, [Trip(reply=refusal(4.8, 0, 5, limit=1))]))
    assert server.times(None) == close(0, 5)


@fake_clock
async def test_502_in_a_bucket_with_steps():
    """It says "0 left", but not when one request is free. Its retry waits until all are."""
    server = Server(steps=True)
    await send(client(server, [Trip(reply=answer(502, 0, 3))]))
    assert server.times(None) == close(0, 3)


# -- Steps and the maximum


@fake_clock
async def test_maximum_is_about_one_request():
    """All requests are free after 60 s, but one is free after 30 s. A maximum of 40 s allows that."""
    server = Server(2, 60, steps=True)  # replace all server commands
    http = client(server, then=Trip(back=0.05), maximum=40)
    await learn(http)
    begin = now()
    await send(http, 3)
    assert now() - begin == pytest.approx(30, abs=0.2)


@fake_clock
async def test_maximum_with_a_long_queue():
    """One request is free after 40 s, and the maximum is 30 s. Whoever finds no token raises at once."""
    server = Server(2, 80, steps=True)
    http = client(server, then=Trip(back=0.05), maximum=30)
    await learn(http)
    begin = now()
    results = await asyncio.gather(*(outcome(send(http)) for _ in range(4)))
    assert sorted(results) == ['RateLimited'] * 2 + ['ok'] * 2
    assert now() - begin < 0.2


@fake_clock
async def test_maximum_shorter_than_a_step():
    """One request is free every 40 s, and the maximum is 30 s. Two requests begin to wait 25 s before the next one is free.
    The first takes it. The second would have to wait for 40 s more, so it raises right then."""
    server = Server(3, 120, steps=True)
    http = client(server, then=Trip(back=0.05), maximum=30)
    await learn(http)
    begin = now()
    await send(http, 3)
    change_trips(http, server, [Trip(back=60)])
    await asyncio.sleep(15)
    first, second = start(send(http)), start(outcome(send(http)))
    assert await second == 'RateLimited'
    assert now() - begin == pytest.approx(40, abs=0.1)
    await first


@fake_clock
async def test_maximum_and_a_request_on_its_way():
    """Two requests of a step of 40 s are used, one by a request that is slow. A third one raises without waiting for it."""
    server = Server(2, 80, steps=True)
    http = client(server, then=Trip(back=0.05), maximum=30)
    await learn(http)
    await send(http)
    change_trips(http, server, then=Trip(back=5))
    slow = start(send(http))
    await asyncio.sleep(1)
    begin = now()
    assert await outcome(send(http)) == 'RateLimited'
    assert now() - begin < 0.1
    await slow


@fake_clock
async def test_maximum_after_a_429():
    """Another program has used 3 requests per 60 s, and the maximum is 30 s. One request can go after 20 s. The other one
    would have to wait for longer than 30 s, so it raises at once, and doesn't wait until the first one has gone."""
    server = Server(3, 60, steps=True)
    server.others(3)
    http = client(server, then=Trip(back=0.05), maximum=30)
    first = start(send(http))
    await asyncio.sleep(1)
    assert await outcome(send(http)) == 'RateLimited'
    assert now() == pytest.approx(1, abs=0.01)
    await first
    assert server.times()[-1] == pytest.approx(20, abs=0.2)


@fake_clock
async def test_maximum_and_two_refused_requests():
    """The same, but Discord refuses both. Only one can use the next step."""
    server = Server(3, 60, steps=True)
    http = client(server, then=Trip(back=0.05), maximum=30)
    await learn(http)
    begin = now()
    server.others(3)
    results = await asyncio.gather(*(outcome(send(http)) for _ in range(2)))
    assert sorted(results) == ['RateLimited', 'ok']
    assert now() - begin == pytest.approx(20, abs=0.3)


@fake_clock
async def test_maximum_after_a_refused_request_has_gone():
    """A request waits for the next token. Then a refused one takes it, because Discord told it to go at this time. The next
    token after that is over 30 s away, so the first one raises right then."""
    server = Server(3, 90, steps=True)
    http = client(server, then=Trip(back=0.05), maximum=30)
    await learn(http)
    await asyncio.sleep(200)
    change_trips(http, server, [Trip(0, 0, 70), Trip(75, 16, 100)])
    begin = now()
    server.others(3)
    both = start(send(http, 2))
    assert await outcome(send(http, at=begin + 92)) == 'RateLimited'
    assert now() - begin == pytest.approx(100, abs=0.1)
    await both


# -- DiscoveryLost, SharedBucketReplaced


ITEM = ('DELETE', '/channels/{channel_id}/messages/last')


@fake_clock
async def test_two_channels_use_a_new_route():
    """Each keeps the limiter that it started with, also after the other one has found the hash."""
    server = Server(1)
    http = client(server, then=Trip(back=0.1))
    await asyncio.gather(send(http), send(http, 2, channel=2), send(http, at=1, channel=2))
    assert server.count(429) == 0


@fake_clock
async def test_limiter_in_use_is_not_replaced():
    """Another route finds out that it uses the same bucket."""
    http = client(Server(), then=Trip(back=0.1))
    await send(http)
    busy = http._buckets['H:1']
    slow, other = start(send(http)), start(send(http, kind=PINS))
    await asyncio.sleep(0.05)
    assert busy.outgoing == 1
    await asyncio.sleep(0.1)
    assert http._buckets['H:1'] is busy
    await asyncio.gather(slow, other)


@BOTH
@fake_clock
async def test_routes_that_share_a_bucket(steps):
    """12 calls on each of 3 routes at once. 429s are possible only until the routes know their hash."""
    server = Server(steps=steps)
    http = client(server, [Trip(back=0.1), Trip(back=0.2), Trip(back=0.3)], Trip(back=0.1))
    await asyncio.gather(*(send(http, 12, kind=kind) for kind in (SEND, PINS, TYPING)))
    assert max(server.times(429), default=0) < 0.35
    assert server.times()[-1] == pytest.approx(31 if steps else 35, abs=1)


@fake_clock
async def test_routes_that_share_a_bucket_in_another_channel():
    """Two routes learn their hash in channel 1. In channel 2, requests already wait on both routes: they share too."""
    server = Server(1)
    http = client(server, [Trip(back=0.5)] * 2)
    waiting = asyncio.gather(send(http, 3, channel=2), send(http, 3, channel=2, kind=PINS))
    await asyncio.sleep(0.01)
    await asyncio.gather(send(http), send(http, kind=PINS))
    await waiting
    # The first request on each route was sent before anybody knew
    assert [when for when in server.times(429) if when > 0.1] == []


@fake_clock
async def test_waiting_requests_move_in_a_fair_order():
    """Requests on both limiters wait in turns. Once they share one, whoever has waited longest is next."""
    server = Server(1)
    http = client(server, then=Trip(back=0.5))
    await send(http, kind=PINS)
    calls = []
    for name in 'abc':
        for kind in (SEND, PINS):
            calls.append(start(send(http, kind=kind, name=name)))
            await asyncio.sleep(0.01)
    # The first POST learns about the bucket from a 429, and goes again
    await asyncio.gather(*calls)
    order = [(request.method, request.path[-1]) for request in server.requests if request.status == 200]
    assert order[1:] == [('POST', 'a'), ('GET', 's'), ('POST', 'b'), ('GET', 's'), ('POST', 'c'), ('GET', 's')]
    assert server.count(429) == 1


@fake_clock
async def test_moved_request_can_be_cancelled():
    server = Server(1)
    http = client(server, then=Trip(back=0.1))
    await send(http, kind=PINS)
    calls = [start(outcome(send(http, kind=kind))) for kind in (SEND, PINS) * 3]
    await asyncio.sleep(1)  # they share one limiter now
    calls[2].cancel()
    await asyncio.sleep(0.01)
    assert [call.done() for call in calls] == [False, False, True, False, False, False]
    await asyncio.gather(*calls)
    assert server.count(200) == 6
    assert now() < 26
    assert server.count(429) == 1
    await asyncio.sleep(1000)
    assert all(bucket.is_inactive() for bucket in http._buckets.values())


@fake_clock
async def test_moved_request_respects_the_maximum():
    """The shared bucket is empty for 600 s, more than the maximum of 30 s. Requests that move there raise at once."""
    server = Server(1, 600)
    http = client(server, then=Trip(back=0.1), maximum=30)
    await send(http, kind=PINS)
    assert await asyncio.gather(*(outcome(send(http)) for _ in range(3))) == ['RateLimited'] * 3
    assert now() < 1
    assert server.count(429) == 1


@fake_clock
async def test_requests_on_their_way_count_on_the_shared_limiter():
    """A SEND is on its way when PINS finds the bucket. Together they use 3 tokens, now and in the next window."""
    server = Server(3)
    http = client(server, [Trip(back=1)], Trip(back=0.1))
    first = start(send(http))
    await send(http, at=0.5, kind=PINS)
    await asyncio.sleep(1)  # both are known now
    assert len({id(bucket) for bucket in http._buckets.values()}) == 1
    await asyncio.gather(first, send(http, 4), send(http, 4, kind=PINS))
    assert server.count(429) == 0


@fake_clock
async def test_requests_that_move_find_tokens():
    """A reply in channel 1 shows that two routes share their buckets. In channel 2 that helps those who wait, at once."""
    server = Server()
    http = client(server, [Trip(), Trip(back=3)])
    await send(http, channel=2, kind=PINS)
    calls = [start(send(http, channel=2)) for _ in range(3)]  # one is on its way, two wait
    await asyncio.sleep(0.5)
    await send(http)
    await asyncio.sleep(0.1)
    assert [call.done() for call in calls] == [False, True, True]
    await asyncio.gather(*calls)


@pytest.mark.parametrize('limit, last', [(1, 40), (2, 20)])
@BOTH
@fake_clock
async def test_merged_twice(limit, last, steps):
    """SEND and PINS share a bucket, and TYPING has another one. PINS moves there while its reply is on its way. So requests
    wait on a limiter that becomes a second one, and that one becomes a third. Everybody follows."""
    server = Server(limit, steps=steps)
    new = Bucket('NEW', limit, 5 / limit if steps else 5, fixed=not steps)
    server.use(new, '.*/typing')
    http = client(server, then=Trip(back=0.1))
    await send(http, kind=PINS)
    await send(http, kind=TYPING)
    server.use(new, '.*/pins')
    change_trips(http, server, [Trip(back=2)], Trip(back=0.1))
    pins = start(send(http, kind=PINS))
    await asyncio.sleep(0.1)
    await asyncio.gather(pins, send(http, 3))
    await asyncio.gather(*(send(http, kind=kind) for kind in (SEND, PINS, TYPING)))
    assert now() < last
    await asyncio.sleep(1000)
    assert all(bucket.is_inactive() for bucket in http._buckets.values())


@fake_clock
async def test_hash_that_changes_to_a_known_one():
    """A route moves to the bucket of another route. The limiter that is there stays, and both use it."""
    server = Server(2)
    server.use(Bucket('OLD', 2, 5, fixed=True), '/channels/1/messages.*')
    http = client(server, then=Trip(back=0.1))
    await asyncio.gather(send(http), send(http, kind=PINS))
    server.use(Bucket('H', 2, 5, fixed=True))
    await send(http)
    assert list(http._buckets) == ['H:1']
    await asyncio.gather(send(http, 3), send(http, 3, kind=PINS))
    assert server.count(429) == 0


@fake_clock
async def test_window_of_the_old_bucket_ends():
    """A route moves to a bucket of another route. When the window of its old bucket ends, the new one's goes on."""
    server = Server(3)
    server.use(Bucket('OLD', 3, 5, fixed=True), '/channels/1/messages.*')
    http = client(server, then=Trip(back=0.01))
    await send(http)  # 0 to 5 s
    server.use(Bucket('H', 3, 5, fixed=True))
    await send(http, at=2, kind=PINS)  # 2 to 7 s
    await send(http)
    await send(http, 3, at=6)
    assert server.count(429) == 0


@fake_clock
async def test_old_bucket_is_used_by_another_route():
    """SEND has left the bucket OLD, and PINS uses a new limiter for it. A slow reply on SEND doesn't remove that one."""
    server = Server()
    server.use(Bucket('OLD', 5, 5, fixed=True))
    http = client(server, then=Trip(back=0.01))
    await send(http)
    await send(http, kind=PINS)
    server.use(Bucket('H', 5, 5, fixed=True), '/channels/1/messages.*')
    change_trips(http, server, [Trip(back=1)], Trip(back=0.01))
    late = start(send(http))
    await asyncio.sleep(0)
    await send(http)
    await send(http, kind=PINS)
    bucket = http._buckets['OLD:1']
    await late
    assert http._buckets['OLD:1'] is bucket


@pytest.mark.parametrize('seed', range(10))
@BOTH
def test_random_traffic(seed, steps):
    """4 routes in 2 channels share a bucket that gets a new hash now and then. No call fails, and no token is lost."""

    async def main():
        rnd = random.Random(seed)
        server = Server(steps=steps)

        def rename(headers):
            headers['X-RateLimit-Bucket'] = f'H{now() // 20}'

        trips = (Trip(rnd.uniform(0.01, 0.1), rnd.uniform(0.01, 0.5), change=rename) for _ in iter(int, 1))
        http = client(server, trips)
        calls = (
            send(http, at=rnd.uniform(0, 60), channel=rnd.randint(1, 2), kind=kind) for kind in KINDS for _ in range(20)
        )
        assert collections.Counter(await asyncio.gather(*map(outcome, calls))) == {'ok': 80}
        await asyncio.sleep(1000)
        assert all(bucket.is_inactive() for bucket in http._buckets.values())

    clock.run(main(), patch_time=False)


KINDS = (SEND, PINS, TYPING, ITEM)


# -- Merging two limiters


@pytest.mark.parametrize('seed', range(40))
@fake_clock
async def test_merges_in_any_order(seed):
    """Limiters become one in any order, while requests use them, wait, are woken and are cancelled."""
    rnd = random.Random(seed)
    http = client(Server())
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

    tasks: List[Any] = []
    everybody = [token(bucket) for bucket in first]  # one for each limiter, only to see where it leads
    for _ in range(60):
        what = rnd.choice(['use', 'use', 'use', 'end', 'cancel', 'merge', 'move'])
        if what == 'use':
            tasks.append(start(use(token(rnd.choice(first)))))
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
            assert bucket.outgoing == sum(user.ratelimit is bucket for user in used)
    while used or waiting:
        while used:
            used.pop().release()
        await asyncio.sleep(0.01)
        assert now() < 10, 'somebody waits forever'
    await asyncio.sleep(1000)
    assert all(bucket.is_inactive() for bucket in http._buckets.values())


@pytest.mark.parametrize('seed', range(100))
@fake_clock
async def test_merge_while_a_refused_request_sleeps(seed):
    """Routes share a bucket. Discord names its hash only later, and then sometimes another one. Another program uses it too, so
    Discord refuses requests, and some sleep until the next step while their limiter becomes one with another. There are global
    limits and cancellations too. Everybody ends, and nothing is counted for good. See specs/http-ratelimit/MergedRetry.tla."""
    rnd = random.Random(seed)
    server = Server(rnd.choice([2, 3, 5]), 10, steps=rnd.random() < 0.8)
    kinds = [SEND, PINS, TYPING]
    http = client(server, then=Trip(back=0.1))
    named_at = rnd.uniform(0, 6)

    def rename(headers):
        if now() < named_at:
            headers.pop('X-RateLimit-Bucket', None)
        elif 'X-RateLimit-Bucket' in headers:
            headers['X-RateLimit-Bucket'] = rnd.choice('HIJ')

    def trips():
        while True:
            reply = refusal(rnd.uniform(0.5, 4), is_global=True) if rnd.random() < 0.04 else None
            yield Trip(there=rnd.uniform(0, 0.1), back=rnd.choice([0.05, 0.1, 2, 4]), change=rename, reply=reply)

    http._HTTPClient__session.trips = trips()
    calls: List[Any] = []
    for _ in range(40):
        what = rnd.choice(['send', 'send', 'send', 'others', 'cancel'])
        if what == 'send':
            calls.append(start(outcome(send(http, kind=rnd.choice(kinds)))))
        elif what == 'others':
            server.others(rnd.randint(1, 2))
        elif calls:
            rnd.choice(calls).cancel()
        await asyncio.sleep(rnd.choice([0, 0.05, 0.5, 1]))
    results = await asyncio.wait_for(asyncio.gather(*calls), 300)
    assert set(results) <= {'ok', 'CancelledError', 'HTTPException'}
    await asyncio.sleep(1000)
    for bucket in http._buckets.values():
        assert bucket.is_inactive() and not bucket._is_retrying and bucket.available > 0


@fake_clock
async def test_merge_counts_the_requests_on_their_way():
    """3 requests are on their way, on two limiters of the same bucket of 5. Then 2 more may be sent."""
    http = client(Server())
    first, second = (http.get_ratelimit(key) for key in 'ab')
    for bucket in (first, second):
        bucket.limit = bucket.remaining = bucket._left = 5
    async with token(first), token(first), token(second):
        http._share_ratelimit('b', first)
        assert (second.outgoing, second.available) == (3, 2)
    assert second.outgoing == 0


@fake_clock
async def test_merged_limiter_was_used_lately():
    """One limiter was used 400 s ago, the other one just now. Together they are in use, so the table keeps them."""
    http = client(Server())
    http.get_ratelimit('old')
    await asyncio.sleep(400)
    http._share_ratelimit('old', http.get_ratelimit('new'))
    assert not http.get_ratelimit('old').is_inactive()


@fake_clock
async def test_merged_limiter_stays_in_the_table():
    """A request holds a token of a limiter that was merged. The survivor is not removed as unused."""
    http = client(Server())
    user = token(http.get_ratelimit('a'))
    async with user:
        await asyncio.sleep(1000)
        http._share_ratelimit('b', http.get_ratelimit('a'))
        http.get_ratelimit('c')
        http._share_ratelimit('c', user.ratelimit)
        await asyncio.sleep(1000)
        for i in range(300):
            http.get_ratelimit(f'other {i}')
        assert http._buckets['a'] is http._buckets['b'] is http._buckets['c'] is user.ratelimit


@fake_clock
async def test_maximum_after_a_merge():
    """The limiter of a refused request is merged into the one where another request waits. That one still raises when the
    refused one has taken the next step."""
    http = client(Server(), maximum=30)
    old, new = http.get_ratelimit('old'), http.get_ratelimit('new')
    refused, slow, waits = token(old), token(new), token(new)
    await refused.acquire()
    await slow.acquire()
    new.limit, new._step, new.expires = 3, 30, now() + 55
    retry = start(refused.acquire_again(10, has_steps=True))
    waiting = start(outcome(waits.acquire()))
    await asyncio.sleep(1)
    old.merge_into(new)
    assert await waiting == 'RateLimited'
    assert now() == pytest.approx(10, abs=0.01)
    await retry
    assert new.outgoing == 2
