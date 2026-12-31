"""Tests how HTTPClient handles rate limits and errors. Discord and the clock are the fakes in tests/fakes.

The sections have the names of the bugs in specs/http-ratelimit/README.md.
"""

from __future__ import annotations

import asyncio
import json
import math
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterable, List, Optional
from unittest.mock import Mock, patch

import pytest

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
    http._global_over = asyncio.Event()
    http._global_over.set()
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
