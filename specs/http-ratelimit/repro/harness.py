"""Runs the real discord.http code against a fake Discord, on a clock that jumps instead of waiting.

Only two things are fake: the aiohttp session (no network) and the clock of the event loop.
"""

from __future__ import annotations

import asyncio
import json
import math
import selectors
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import discord.http
from discord.http import HTTPClient, Route


class _JumpingSelector(selectors.DefaultSelector):
    """Instead of sleeping until the next timer, moves the clock to it."""

    now = 0.0

    def select(self, timeout: Optional[float] = None) -> List[Any]:
        if timeout is None:
            raise RuntimeError('every task is stuck: no timer is left that could wake one')
        if timeout > 0 and self.now > 1e7:
            raise RuntimeError('every task has been stuck for months')
        self.now += max(1e-9, timeout)  # a real clock never stands still
        return []  # there are no sockets


class FakeClockLoop(asyncio.SelectorEventLoop):
    def __init__(self, start: float, tick: float) -> None:
        self._jumping = _JumpingSelector()
        super().__init__(self._jumping)
        self._clock_resolution = 1e-12
        self._tick = tick
        self._jumping.now = start

    def time(self) -> float:
        if self._tick:
            return math.floor(self._jumping.now / self._tick) * self._tick
        return self._jumping.now

    # A real loop opens a pair of sockets to be woken by other threads. Thousands of loops use up the ports of a machine.
    def _make_self_pipe(self) -> None:
        self._ssock = self._csock = None

    def _close_self_pipe(self) -> None:
        pass


class FakeResponse:
    def __init__(self, status: int, headers: Dict[str, str], body: Any, *, body_delay: float = 0.0) -> None:
        self.status = status
        self.reason = 'fake'
        self.headers = {'content-type': 'application/json', 'Via': '1.1 google', **headers}
        self._body = body
        self._body_delay = body_delay

    async def text(self, encoding: str = 'utf-8') -> str:
        if self._body_delay:
            await asyncio.sleep(self._body_delay)
        return json.dumps(self._body)


DISCORD_CLOCK = 1_700_000_000.0  # what Discord's clock shows when ours shows 0


def bucket_headers(limit: int, remaining: int, reset_after: Any, bucket: str = 'H') -> Dict[str, str]:
    """The headers of a reply that Discord sends now. Discord rounds its times to milliseconds."""
    headers = {
        'X-Ratelimit-Limit': str(limit),
        'X-Ratelimit-Remaining': str(remaining),
        'X-Ratelimit-Reset-After': str(reset_after),
        'X-Ratelimit-Bucket': bucket,
    }
    if isinstance(reset_after, (int, float)):
        headers['X-Ratelimit-Reset-After'] = f'{reset_after:.3f}'
        headers['X-Ratelimit-Reset'] = f'{DISCORD_CLOCK + asyncio.get_running_loop().time() + reset_after:.3f}'
    return headers


def ok(limit: int, remaining: int, reset_after: Any, bucket: str = 'H') -> FakeResponse:
    return FakeResponse(200, bucket_headers(limit, remaining, reset_after, bucket), {'ok': True})


def too_many(retry_after: Any, headers: Optional[Dict[str, str]] = None, *, is_global: bool = False) -> FakeResponse:
    return FakeResponse(429, headers or {}, {'retry_after': retry_after, 'global': is_global})


ROUNDING = 0.001  # the headers are that exact. A real request is on its way for longer than this.


class FakeDiscord:
    """Counts requests per bucket like Discord does. ``bucket_of`` maps a URL to (hash, full bucket key).

    Discord has two kinds of buckets, see https://github.com/zacker150/discord.py/pull/235. Usually all requests are free
    again when the window ends. With ``steps``, one is free after each `window / limit` seconds, and every request moves
    the end by that much.
    """

    def __init__(self, limit: int, window: float, *, steps: bool = False) -> None:
        self.limit, self.window, self.steps = limit, window, steps
        self.buckets: Dict[Any, Tuple[int, float]] = {}  # key -> used, window end. With steps, `used` isn't.
        self.global_until = 0.0
        self.log: List[Tuple[float, str, str]] = []  # when it arrived, url, outcome

    def bucket_of(self, url: str) -> Tuple[str, str]:
        return 'H', url

    def handle(self, url: str) -> FakeResponse:
        now = asyncio.get_running_loop().time()
        if now < self.global_until - ROUNDING:
            self.log.append((now, url, 'global 429'))
            return too_many(self.global_until - now, is_global=True)
        name, key = self.bucket_of(url)
        left, reset_after, retry_after = self.take(key)
        self.log.append((now, url, 'ok' if retry_after is None else '429'))
        if retry_after is not None:
            return too_many(retry_after, bucket_headers(self.limit, left, reset_after, name))
        return ok(self.limit, left, reset_after, name)

    def take(self, key: Any) -> Tuple[int, float, Optional[float]]:
        """Counts a request. Returns Remaining, Reset-After, and `retry_after` if Discord refuses it."""
        now, retry_after = asyncio.get_running_loop().time(), None
        used, end = self.buckets.get(key, (0, 0.0))
        if self.steps:
            step = self.window / self.limit
            if max(end, now) + step > now + self.window + ROUNDING:
                retry_after = max(end + step - now - self.window, 0.3)
            else:
                end = max(end, now) + step
                self.buckets[key] = (0, end)
            return max(math.floor((now + self.window - end + ROUNDING) / step), 0), end - now, retry_after
        if now >= end - ROUNDING:
            used, end = 0, now + self.window
        if used >= self.limit:
            return 0, end - now, end - now
        self.buckets[key] = (used + 1, end)
        return self.limit - used - 1, end - now, None

    def count(self, outcome: str) -> int:
        return sum(1 for _, _, o in self.log if o == outcome)


Handler = Callable[[str], Awaitable[FakeResponse]]


class _Exchange:
    def __init__(self, handler: Handler, url: str) -> None:
        self.handler, self.url = handler, url

    async def __aenter__(self) -> FakeResponse:
        return await self.handler(self.url)

    async def __aexit__(self, *args: Any) -> None:
        pass


class FakeSession:
    closed = False

    def __init__(self, handler: Handler) -> None:
        self.handler = handler

    def request(self, method: str, url: str, **kwargs: Any) -> _Exchange:
        return _Exchange(self.handler, f'{method} {url.rsplit("/v10", 1)[1]}')


def client(handler: Handler, *, max_ratelimit_timeout: Optional[float] = None) -> HTTPClient:
    http = HTTPClient(asyncio.get_running_loop(), max_ratelimit_timeout=max_ratelimit_timeout)
    http._HTTPClient__session = FakeSession(handler)  # type: ignore
    http._global_over = asyncio.Event()  # not used by the fixed code
    http._global_over.set()
    return http


def token(bucket: Any) -> Any:
    """What a request holds while it uses a bucket. In today's code, that is the bucket itself."""
    return getattr(discord.http, '_RatelimitToken', lambda bucket: bucket)(bucket)


def send(channel: int = 1) -> Route:
    return Route('POST', '/channels/{channel_id}/messages', channel_id=channel)


def run(main: Callable[[], Awaitable[Any]], *, start: float = 0.0, cancel: bool = True, tick: float = 0.0) -> Any:
    """Like asyncio.run. With ``cancel=False`` the loop is closed while tasks still wait.

    The clock shows only multiples of ``tick``. On Windows that is 1/64 s before Python 3.13.
    """
    loop = FakeClockLoop(start, tick)
    errors: List[Dict[str, Any]] = []  # exceptions in callbacks, for example in a timer. Nothing awaits those.
    loop.set_exception_handler(lambda loop, context: errors.append(context))
    try:
        result = loop.run_until_complete(main())
        assert not [e for e in errors if 'handle' in e], errors
        return result
    finally:
        for task in asyncio.all_tasks(loop) if cancel else ():
            task.cancel()
        loop.call_later(1000, lambda: None)
        loop.run_until_complete(asyncio.sleep(0))
        loop.close()
