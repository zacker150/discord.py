"""Runs the real discord.http code against a fake Discord, on a clock that jumps instead of waiting.

Only two things are fake: the aiohttp session (no network) and the clock of the event loop and `time.monotonic`.
"""

from __future__ import annotations

import asyncio
import json
import selectors
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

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
        return super().select(0)


class FakeClockLoop(asyncio.SelectorEventLoop):
    def __init__(self, start: float) -> None:
        self._jumping = _JumpingSelector()
        super().__init__(self._jumping)
        self._clock_resolution = 1e-12
        self._jumping.now = start

    def time(self) -> float:
        return self._jumping.now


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
        headers['X-Ratelimit-Reset'] = f'{DISCORD_CLOCK + time.monotonic() + reset_after:.3f}'
    return headers


def ok(limit: int, remaining: int, reset_after: Any, bucket: str = 'H') -> FakeResponse:
    return FakeResponse(200, bucket_headers(limit, remaining, reset_after, bucket), {'ok': True})


def too_many(retry_after: Any, headers: Optional[Dict[str, str]] = None, *, is_global: bool = False) -> FakeResponse:
    return FakeResponse(429, headers or {}, {'retry_after': retry_after, 'global': is_global})


ROUNDING = 0.001  # the headers are that exact. A real request is on its way for longer than this.


class FakeDiscord:
    """Counts requests per bucket like Discord does. ``bucket_of`` maps a URL to (hash, full bucket key)."""

    def __init__(self, limit: int, window: float) -> None:
        self.limit, self.window = limit, window
        self.buckets: Dict[str, Tuple[int, float]] = {}  # key -> used, window end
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
        used, end = self.buckets.get(key, (0, 0.0))
        if now >= end - ROUNDING:
            used, end = 0, now + self.window
        if used >= self.limit:
            self.log.append((now, url, '429'))
            return too_many(end - now, bucket_headers(self.limit, 0, end - now, name))
        self.buckets[key] = (used + 1, end)
        self.log.append((now, url, 'ok'))
        return ok(self.limit, self.limit - used - 1, end - now, name)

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


def send(channel: int = 1) -> Route:
    return Route('POST', '/channels/{channel_id}/messages', channel_id=channel)


def run(main: Callable[[], Awaitable[Any]], *, start: float = 0.0, cancel: bool = True) -> Any:
    """Like asyncio.run. With ``cancel=False`` the loop is closed while tasks still wait."""
    loop = FakeClockLoop(start)
    loop.set_exception_handler(lambda loop, context: None)
    real, time.monotonic = time.monotonic, loop.time
    try:
        return loop.run_until_complete(main())
    finally:
        for task in asyncio.all_tasks(loop) if cancel else ():
            task.cancel()
        loop.call_later(1000, lambda: None)
        loop.run_until_complete(asyncio.sleep(0))
        loop.close()
        time.monotonic = real
