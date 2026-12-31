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


@pytest.mark.parametrize('is_global, when', [(True, 5)])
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
    assert http._buckets['H:1'] is bucket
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


@fake_clock
async def test_success_that_names_another_bucket():
    """That is a new hash, and not a second limit."""
    http = client(Server(), [Trip(), Trip(reply=answer(200, 4, 5, bucket='NEW'))])
    for _ in range(2):
        await send(http)
    assert http._bucket_hashes == {route().key: 'NEW'}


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
                await user.acquire_again()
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


@fake_clock
async def test_window_changes_while_the_body_is_read():
    """A 502 says "0 left". When its body arrives, that window is over and the next one is used up. Wait for the backoff."""
    server = Server(2)
    http = client(server, [Trip(), Trip(body=6, status=502)])
    await asyncio.gather(send(http, 2), send(http, at=5.5))
    assert server.times(None) == close(0, 0, 5.5, 7)
