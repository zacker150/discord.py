"""An event loop whose clock jumps to the next timer, so a 24 hour sleep takes no real time.

Only the clock is fake: `discord.ext.tasks`, `discord.utils` and asyncio run unmodified.
"""

import asyncio
import datetime as real
import types
from unittest import mock

import discord.utils
from discord.ext import tasks

START = real.datetime(2030, 1, 1, 7, 0, 0, tzinfo=real.timezone.utc)  # 07:00 UTC


class VirtualLoop(asyncio.SelectorEventLoop):
    def __init__(self):
        super().__init__()
        self.now = 0.0
        self.wall_offset = 0.0  # how far the date is ahead of the timers
        self.errors = []  # what asyncio would log, e.g. an exception raised in a done callback
        self.set_exception_handler(lambda loop, context: self.errors.append(context))
        select = self._selector.select

        def jump(timeout=None):
            if timeout is None:
                raise RuntimeError('deadlock: nothing is scheduled')
            if timeout > 0:
                self.now += timeout + 1e-5  # real timers also fire slightly late
            return select(0)

        self._selector.select = jump

    def time(self):
        return self.now


def run(coro_function, expected=None):
    """Runs a scenario to the end on a fresh virtual clock and returns its result.

    Fails if asyncio logged an error, except one with the message `expected`.
    """
    loop = VirtualLoop()

    class FakeDatetime(real.datetime):
        @classmethod
        def now(cls, tz=None):
            now = START + real.timedelta(seconds=loop.now + loop.wall_offset)
            return cls.fromtimestamp(now.timestamp(), tz)

    shim = types.SimpleNamespace(**{k: getattr(real, k) for k in ('date', 'time', 'timedelta', 'timezone', 'tzinfo')})
    shim.datetime = FakeDatetime
    try:
        with mock.patch.object(tasks, 'datetime', shim), mock.patch.object(discord.utils, 'datetime', shim):
            result = loop.run_until_complete(coro_function(loop))
        unexpected = [e for e in loop.errors if expected is None or str(e.get('exception')) != expected]
        assert not unexpected, f'asyncio logged {unexpected}'
        return result
    finally:
        for _ in range(3):  # a loop with a pending restart starts once more
            for task in asyncio.all_tasks(loop):
                task.cancel()
            loop.run_until_complete(settle())
        loop.close()


async def settle(passes=10):
    """Lets everything that is ready run, without moving the clock."""
    for _ in range(passes):
        await asyncio.sleep(0)
