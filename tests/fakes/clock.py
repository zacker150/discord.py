"""Run in-memory scenarios on virtual time. For network tests use a real loop and skip()."""

import asyncio
import contextlib
import datetime
import functools
import math
import time
import types
from typing import Any
from unittest.mock import patch


class Hang(RuntimeError):
    """No work or timer can wake this loop."""


class UnsafeJump(RuntimeError):
    """A real producer could still beat the timer."""


def _advance(now, seconds):
    if seconds < 0 or not math.isfinite(now + seconds):
        raise ValueError(seconds)
    return now + seconds


def _poll(now, deadline, ready, external, sockets):
    """Return the new time, or None to wait for a promised wake-up."""
    if ready:
        return now
    if external:
        return None
    if sockets:
        raise UnsafeJump('Use a real loop and skip() after acknowledging expected I/O')
    if deadline is None or deadline == math.inf:
        raise Hang('nothing left to wake the loop')
    return max(now, deadline)


class FakeClockLoop(asyncio.SelectorEventLoop):
    """An asyncio selector loop. Declare asynchronous thread producers with external()."""

    # CPython's selector loop hooks are not in typeshed.
    _selector: Any
    _scheduled: Any
    _ready: Any
    _default_executor: Any

    def __init__(self, start=0.0):
        super().__init__()
        self._now = _advance(0, float(start))
        self.wall_offset = 0.0
        self.errors = []
        self._tasks = set()
        self._conditions = {}
        self._settling = []
        self._external = 0
        self.set_exception_handler(lambda _, context: self.errors.append(context))
        self._select = self._selector.select
        self._selector.select = self._poll

    @property
    def now(self):
        return self._now

    def time(self):
        return self._now

    def _sockets(self):
        # The loop owns a self-pipe used by call_soon_threadsafe.
        return len(self._selector.get_map()) > 1

    def _poll(self, timeout=None):
        events = self._select(0)
        # asyncio has removed cancelled heap heads. Read the absolute deadline:
        # the selector timeout can be rounded or capped at one day.
        deadline = self._scheduled[0].when() if self._scheduled else None
        now = _poll(self.now, deadline, events or self._ready or timeout == 0, self._external, self._sockets())
        if now is None:
            events = self._select(None)
        else:
            self._now = now
        # asyncio selects handles strictly below time() + _clock_resolution.
        self._clock_resolution = math.ldexp(1.0, max(-1074, math.frexp(self.now)[1] - 53)) if self.now else 5e-324
        return events

    def _run_once(self):
        getattr(super(), '_run_once')()
        for future, condition in list(self._conditions.items()):
            if not future.done():
                try:
                    if not condition():
                        continue
                except Exception as error:
                    future.set_exception(error)
                else:
                    future.set_result(None)
            del self._conditions[future]
        if self._settling and not self._ready:
            for future in self._settling:
                if not future.done():
                    future.set_result(None)
            self._settling.clear()

    @contextlib.contextmanager
    def external(self):
        """Freeze time until a known producer wakes the loop. Enter on the loop thread."""
        self._external += 1
        try:
            yield
        finally:
            self._external -= 1

    def call_at(self, when, callback: Any, *args, context=None):
        if math.isnan(when):
            raise ValueError('NaN deadline')
        return super().call_at(when, callback, *args, context=context)

    def run_in_executor(self, executor, func, *args):
        future = super().run_in_executor(executor, func, *args)
        self._external += 1

        def done(_):
            self._external -= 1

        future.add_done_callback(done)
        return future

    def create_task(self, coro, **kwargs):
        task = super().create_task(coro, **kwargs)
        # Keep failed tasks until the end: asyncio otherwise logs only on GC.
        self._tasks.add(task)
        return task

    def check_errors(self):
        for task in self._tasks:
            if getattr(task, '_log_traceback', False):
                self.errors.append(dict(message='Task exception was never retrieved', exception=task.exception()))
        self._tasks.clear()
        if self.errors:
            errors, self.errors = self.errors, []
            raise AssertionError(errors) from errors[0].get('exception')

    def finish(self):
        """Cancel remaining tasks, including those started by cancellation handlers."""
        try:
            while True:
                tasks = asyncio.all_tasks(self)
                if not tasks:
                    break
                for task in tasks:
                    task.cancel()
                self.run_until_complete(asyncio.wait(tasks))
            self.run_until_complete(self.shutdown_asyncgens())
            if self._default_executor is not None:
                if hasattr(self, 'shutdown_default_executor'):
                    with self.external():
                        self.run_until_complete(self.shutdown_default_executor())
                else:  # Python 3.8
                    self._default_executor.shutdown(wait=True)
        finally:
            self.close()
        self.check_errors()


@contextlib.contextmanager
def _clocks(loop, wall_start, patch_datetime):
    def wall():
        return wall_start + loop.time() + loop.wall_offset

    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.multiple(time, monotonic=loop.time, perf_counter=loop.time, time=wall))
        if patch_datetime:
            import discord.utils
            from discord.ext import tasks

            class DateTime(datetime.datetime):
                @classmethod
                def now(cls, tz=None):
                    return cls.fromtimestamp(wall(), tz)

            shim = types.SimpleNamespace(**vars(datetime))
            shim.datetime = DateTime
            for module in (discord.utils, tasks):
                stack.enter_context(patch.object(module, 'datetime', shim))
        yield


def run(coro, *, start=0.0, patch_time=True, wall_start=1700000000.0, patch_datetime=False):
    """Run one coroutine on a fresh loop. Clock patches are process-wide for this call."""
    loop = FakeClockLoop(start)
    with _clocks(loop, wall_start, patch_datetime) if patch_time else contextlib.nullcontext():
        try:
            return loop.run_until_complete(coro)
        finally:
            loop.finish()


def fake_clock(test):
    @functools.wraps(test)
    def wrapper(*args, **kwargs):
        return run(test(*args, **kwargs))

    return wrapper


class ThreadClock:
    """A module-local replacement for time in synchronous adapters."""

    def __init__(self, before_sleep=None):
        import threading

        self._lock = threading.Lock()
        self._now = 0.0
        self.before_sleep = before_sleep

    def monotonic(self):
        with self._lock:
            return self._now

    def sleep(self, seconds):
        _advance(0, seconds)
        if seconds and self.before_sleep:
            self.before_sleep(seconds)
        with self._lock:
            self._now = _advance(self._now, seconds)


def skip(seconds):
    """Expire timers on a dedicated real loop after a protocol barrier, e.g. an ACK."""
    loop: Any = asyncio.get_running_loop()
    if isinstance(loop, FakeClockLoop):
        if loop._sockets() or loop._external:
            raise UnsafeJump('a real producer is active')
        loop._now = _advance(loop.time(), seconds)
    else:
        # Keep a single offset on this loop, even after many skips.
        if not hasattr(loop, '_fake_offset'):
            original = loop.time
            loop._fake_offset = 0.0
            loop.time = lambda: original() + loop._fake_offset
        loop._fake_offset = _advance(loop._fake_offset, seconds)


async def settle():
    """Drain the ready queue without waiting for future timers or for bytes in transit."""
    loop: Any = asyncio.get_running_loop()
    if isinstance(loop, FakeClockLoop):
        future = loop.create_future()
        loop._settling.append(future)
        await future
        return
    while True:
        await asyncio.sleep(0)
        if not loop._ready:
            return


async def until(condition):
    """Wait for a predicate, advancing virtual time only to existing deadlines."""
    loop: Any = asyncio.get_running_loop()
    if isinstance(loop, FakeClockLoop):
        if not condition():
            future = loop.create_future()
            loop._conditions[future] = condition
            await future
    else:
        while not condition():
            await asyncio.sleep(0.001)
