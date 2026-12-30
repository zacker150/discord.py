"""Virtual asyncio time for in-memory tests. Use skip after explicit barriers on real loops."""

import asyncio
import functools
import math
import time
from unittest.mock import patch


class Hang(RuntimeError):
    """No work or timer can wake this loop."""


class FakeClockLoop(asyncio.SelectorEventLoop):
    def __init__(self, start=0.0):
        self.now = float(start)
        self.errors = []
        super().__init__()
        self.set_exception_handler(lambda _, context: self.errors.append(context))
        select = self._selector.select

        def poll(timeout=None):
            events = select(0)
            if not events and timeout != 0:
                if len(self._selector.get_map()) > 1:
                    raise RuntimeError('Use a real loop and skip() with sockets')
                if timeout is None:
                    raise Hang('nothing left to wake the loop')
                self.now = self._scheduled[0].when()
            self._clock_resolution = math.ulp(self.now)
            return events

        self._selector.select = poll

    def time(self):
        return self.now


def run(coro, *, start=0.0, patch_time=True):
    loop = FakeClockLoop(start)
    clocks = dict(monotonic=loop.time, perf_counter=loop.time, time=lambda: 1700000000 + loop.time())
    with patch.multiple(time, **clocks) if patch_time else __import__('contextlib').nullcontext():
        try:
            result = loop.run_until_complete(coro)
        finally:
            try:
                tasks = asyncio.all_tasks(loop)
                for task in tasks:
                    task.cancel()
                if tasks:
                    loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
                loop.run_until_complete(loop.shutdown_asyncgens())
            finally:
                loop.close()
        if loop.errors:
            raise AssertionError(loop.errors)
        return result


def fake_clock(test):
    @functools.wraps(test)
    def wrapper(*args, **kwargs):
        return run(test(*args, **kwargs))

    return wrapper


def skip(seconds):
    """Advance a real loop only after the test has accounted for all expected I/O."""
    loop = asyncio.get_running_loop()
    if seconds < 0 or not math.isfinite(seconds):
        raise ValueError(seconds)
    if isinstance(loop, FakeClockLoop):
        loop.now += seconds
    else:
        original = loop.time
        loop.time = lambda: original() + seconds


async def settle():
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(0)
        if not loop._ready:
            return


async def until(condition):
    while not condition():
        await asyncio.sleep(0.001)
