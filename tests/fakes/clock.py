"""Run in-memory scenarios on virtual time. For network tests use a real loop and skip()."""

import asyncio
import concurrent.futures
import contextlib
import contextvars
import datetime
import functools
import math
import threading
import time
import types
import weakref
from typing import Any
from unittest.mock import patch


class Hang(RuntimeError):
    """No work or timer can wake this loop."""


class EndlessLoop(RuntimeError):
    """Something keeps this loop busy without ever letting its time go on."""


class UnsafeJump(RuntimeError):
    """A real producer could still beat the timer."""


def _advance(now, seconds):
    if seconds < 0 or not math.isfinite(now + seconds):
        raise ValueError(seconds)
    if seconds and now + seconds == now:
        raise ValueError('skip is smaller than the clock precision')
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
    _asyncgens: Any

    # So many turns at one moment are an endless loop, such as a task that starts itself again without a pause.
    # Without this a regression would hang. A run can have any number of turns if its time goes on.
    endless = 1_000_000

    def __init__(self, start=0.0):
        super().__init__()
        self._now = _advance(0, float(start))
        self._turns = 0  # at this moment
        self._moment = self._now
        self._busy: dict[str, None] = {}
        self.wall_offset = 0.0
        # Real timers fire a little after their deadline. Exactly on time, code can wait for the date to pass forever.
        self.late = 0.0
        self.errors = []
        self._tasks = weakref.WeakSet()
        self._conditions = {}
        self._settling = []
        self._external = 0
        self._workers = set()
        self._finalizing = {}
        self.set_exception_handler(lambda _, context: self.errors.append(context))
        self._select_io = self._selector.select
        self._selector.select = self._poll

    @property
    def now(self):
        return self._now

    def time(self):
        return self._now

    def _make_self_pipe(self):
        # On Windows each socketpair consumes a local TCP connection. A loop
        # without real I/O needs only its own event for cross-thread wakeups.
        self._wake = threading.Event()
        self._pipe = False

    def _close_self_pipe(self):
        if self._pipe:
            getattr(super(), '_close_self_pipe')()

    def _write_to_self(self):
        self._wake.set()
        if self._pipe:
            getattr(super(), '_write_to_self')()

    def _sockets(self):
        return len(self._selector.get_map()) > int(self._pipe)

    def _select(self, timeout):
        if self._sockets() or self._pipe:
            if timeout != 0 and not self._pipe:
                # Only a blocking wait on both sockets and a thread needs a pipe.
                count = getattr(self, '_internal_fds')
                try:
                    getattr(super(), '_make_self_pipe')()
                except BaseException:
                    # Registration or setblocking can fail after allocation.
                    for sock in (getattr(self, '_ssock', None), getattr(self, '_csock', None)):
                        if sock is not None:
                            sock.close()
                    self._internal_fds = count
                    raise
                self._pipe = True
                if self._wake.is_set():
                    timeout = 0
            events = self._select_io(timeout)
        else:
            self._wake.wait(timeout)
            events = []
        self._wake.clear()
        return events

    def _poll(self, timeout=None):
        events = self._select(0)
        # asyncio has removed cancelled heap heads. Read the absolute deadline:
        # the selector timeout can be rounded or capped at one day.
        deadline = self._scheduled[0].when() if self._scheduled else None
        now = _poll(
            self.now, deadline, events or self._ready or timeout == 0, self._external or self._workers, self._sockets()
        )
        if now is None:
            if self._external or self._sockets() or deadline is None or deadline == math.inf:
                events = self._select(None)
            else:
                # A worker may itself await a coroutine with a timer. Pace
                # virtual time by actual elapsed time while it is running.
                start = time.perf_counter_ns()
                events = self._select(min(deadline - self.now, threading.TIMEOUT_MAX))
                elapsed = (time.perf_counter_ns() - start) / 1e9
                self._now = min(deadline, self.now + elapsed)
        else:
            self._now = now + self.late if now > self.now else now
        self._watch(events)
        # asyncio selects handles strictly below time() + _clock_resolution.
        if hasattr(math, 'ulp'):
            self._clock_resolution = math.ulp(self.now)
        else:
            self._clock_resolution = math.ldexp(1.0, max(-1074, math.frexp(self.now)[1] - 53)) if self.now else 5e-324
        return events

    def _watch(self, events):
        if events or self._external or self._workers or self._now != self._moment:
            self._turns, self._moment = 0, self._now
            return
        self._turns += 1
        if self._turns > self.endless - 10:
            for handle in self._ready:
                owner = getattr(handle._callback, '__self__', None)
                self._busy[repr(owner if isinstance(owner, asyncio.Task) else handle)] = None
        if self._turns >= self.endless:
            busy, self._busy = ', '.join(self._busy), {}
            self._turns = 0
            raise EndlessLoop(f'{self.endless} turns at {self.now} s, and still busy with {busy}')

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
        if self._settling and not self._ready and not _due(self):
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
        getattr(self, '_check_closed')()
        if executor is None:
            if hasattr(self, '_check_default_executor'):
                getattr(self, '_check_default_executor')()
            if self._default_executor is None:
                self.set_default_executor(concurrent.futures.ThreadPoolExecutor())
            executor = self._default_executor
        # Cancellation of wrap_future does not imply the worker stopped.
        job = executor.submit(func, *args)
        self._workers.add(job)
        # A job can finish during wrap_future. Its later callback then runs
        # here, even while the worker is still posting the result. Guard
        # both lifetimes since either callback can reach the loop first.
        wrapped = asyncio.wrap_future(job, loop=self)
        job.add_done_callback(lambda done: self.call_soon_threadsafe(self._workers.discard, done))
        self._workers.add(wrapped)
        wrapped.add_done_callback(self._workers.discard)
        return wrapped

    def call_soon(self, callback: Any, *args, context=None):
        # Task.__init__ schedules its first step even for directly built tasks.
        # GC reports unobserved errors through our exception handler. Only
        # still-referenced tasks need an explicit check at shutdown.
        task = getattr(callback, '__self__', None)
        if isinstance(task, asyncio.Task):
            self._tasks.add(task)
        return super().call_soon(callback, *args, context=context)

    def create_task(self, coro, **kwargs):
        # Eager task factories may finish before scheduling a first step.
        task = super().create_task(coro, **kwargs)
        self._tasks.add(task)
        return task

    def check_errors(self):
        for task in list(self._tasks):
            if getattr(task, '_log_traceback', False):
                self.errors.append(dict(message='Task exception was never retrieved', exception=task.exception()))
        self._tasks.clear()
        if self.errors:
            errors, self.errors = self.errors, []
            raise AssertionError(errors) from errors[0].get('exception')

    def _asyncgen_finalizer_hook(self, agen):
        # Track the interval before the task is created too. The last
        # reference can disappear on the very last turn of the scenario.
        self._asyncgens.discard(agen)
        if not self.is_closed():
            self._finalizing[agen] = None
            self.call_soon_threadsafe(self._start_finalizer, agen)

    def _start_finalizer(self, agen):
        def completed(task):
            del self._finalizing[agen]
            if not task.cancelled() and (error := task.exception()) is not None:
                self.errors.append(dict(message='async generator cleanup', exception=error))

        task = self._finalizing[agen] = self.create_task(agen.aclose())
        task.add_done_callback(completed)

    def _cancel(self, tasks):
        for task in tasks:
            task.cancel()
        if tasks:
            # A future, not a task: cleanup may wait for all_tasks(). Exceptions
            # stay available to done callbacks and check_errors.
            finished = self.create_future()
            left = set(tasks)

            def done(task):
                left.discard(task)
                if not left and not finished.done():
                    finished.set_result(None)

            for task in tasks:
                task.add_done_callback(done)
            self.run_until_complete(finished)

    def finish(self):
        """Cancel a snapshot, close remaining generators, then drain ready callbacks."""
        stalled = None
        try:
            tasks = asyncio.all_tasks(self)
            while (
                tasks or self._ready or _due(self) or self._asyncgens or self._finalizing or self._workers or self._external
            ):
                try:
                    self._cancel(tasks - set(self._finalizing.values()))
                    for agen in list(self._asyncgens):
                        self._asyncgens.discard(agen)
                        self._start_finalizer(agen)
                    if self._finalizing:
                        self.run_until_complete(until(lambda: not self._finalizing))
                    if self._workers or self._external:
                        self.run_until_complete(until(lambda: not (self._workers or self._external)))
                    if self._ready or _due(self):
                        # One batch before the next snapshot, even if a new
                        # background task continuously reschedules itself.
                        self.stop()
                        self.run_forever()
                except Hang:
                    pending = asyncio.all_tasks(self)
                    stalled = Hang(f'cleanup stalled with no remaining wake-up: {list(self._finalizing)!r} {pending!r}')
                    self._cancel(pending)
                tasks = asyncio.all_tasks(self)
            if self._default_executor is not None:
                self._default_executor.shutdown(wait=True)
        finally:
            self.close()
        try:
            self.check_errors()
        finally:
            if stalled:
                raise stalled


@contextlib.contextmanager
def _datetimes(wall):
    import discord.utils
    from discord.ext import tasks

    class DateTime(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(wall(), tz)

    shim = types.SimpleNamespace(**vars(datetime))
    shim.datetime = DateTime
    with patch.object(discord.utils, 'datetime', shim), patch.object(tasks, 'datetime', shim):
        yield


@contextlib.contextmanager
def wall(now):
    """Let time.time() and the library's datetimes follow now(), in Unix seconds. For real loops and sockets.

    These need the monotonic clocks, which keep running. The patch is process-wide, so fakes without a clock of
    their own follow now() too. Give them the other one if the bot's clock shall differ from Discord's.
    """
    with patch.object(time, 'time', now), _datetimes(now):
        yield


@contextlib.contextmanager
def _clocks(loop, wall_start, patch_datetime):
    def wall():
        return wall_start + loop.time() + loop.wall_offset

    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.multiple(time, monotonic=loop.time, perf_counter=loop.time, time=wall))
        if patch_datetime:
            stack.enter_context(_datetimes(wall))
        yield


def run(coro, *, start=0.0, patch_time=True, wall_start=1700000000.0, patch_datetime=False):
    """Run one coroutine on a fresh loop. Clock patches are process-wide for this call."""
    loop = FakeClockLoop(start)
    with _clocks(loop, wall_start, patch_datetime) if patch_time else contextlib.nullcontext():
        try:
            result = loop.run_until_complete(coro)
        except BaseException as primary:
            try:
                loop.finish()
            except BaseException as cleanup:
                if primary.__cause__ is None:
                    raise primary from cleanup
                cleanup.__context__ = primary.__context__
                primary.__context__ = cleanup
                if add_note := getattr(primary, 'add_note', None):
                    add_note(f'Shutdown also failed: {cleanup!r}')
            raise
        loop.finish()
        return result


def fake_clock(test=None, **options):
    """Give a test function to run(). The options are those of run().

    Without patch_datetime=True the library's dates stay at the real time, while snowflakes that follow time.time()
    don't. Interactions then count as expired, and Context.send() silently sends a message to the channel instead.
    """
    if test is None:
        return functools.partial(fake_clock, **options)

    @functools.wraps(test)
    def wrapper(*args, **kwargs):
        return run(test(*args, **kwargs), **options)

    return wrapper


class ThreadClock:
    """A module-local replacement for time in synchronous adapters."""

    def __init__(self, before_sleep=None):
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
        if loop._sockets() or loop._external or any(not f.done() for f in loop._workers):
            raise UnsafeJump('a real producer is active')
        loop._now = _advance(loop.time(), seconds)
    else:
        target = _advance(loop.time(), seconds)
        # settle() changes the resolution while it waits
        if target + getattr(loop, '_fake_resolution', loop._clock_resolution) == target:
            raise ValueError('skip would make the clock resolution unrepresentable')
        # Keep a single offset on this loop, even after many skips.
        if not hasattr(loop, '_fake_offset'):
            original = loop.time
            loop._fake_offset = 0.0
            loop.time = lambda: original() + loop._fake_offset
        loop._fake_offset = _advance(loop._fake_offset, seconds)


def _due(loop):
    return any(not handle.cancelled() and handle.when() <= loop.time() for handle in loop._scheduled)


async def settle():
    """Drain the ready queue without waiting for future timers or for bytes in transit."""
    loop: Any = asyncio.get_running_loop()
    if isinstance(loop, FakeClockLoop):
        future = loop.create_future()
        loop._settling.append(future)
        await future
        return
    # A single observer avoids keeping other settle() callers runnable.
    if not hasattr(loop, '_fake_settled'):
        loop._fake_resolution = loop._clock_resolution
        done = loop._fake_settled = loop.create_future()

        def check():
            if loop._ready or _due(loop):
                # asyncio runs a timer early if its time comes within the resolution of the clock: 16 ms on Windows before
                # Python 3.13. A task that sleeps for less than that, over and over, would always be ready.
                loop._clock_resolution = math.ulp(loop.time())
                loop.call_soon(check)
            else:
                loop._clock_resolution = loop._fake_resolution
                del loop._fake_settled, loop._fake_resolution
                done.set_result(None)

        loop.call_soon(check)
    await asyncio.shield(loop._fake_settled)


async def until(condition):
    """Wait for a predicate, advancing virtual time only to existing deadlines."""
    loop: Any = asyncio.get_running_loop()
    if isinstance(loop, FakeClockLoop):
        check = functools.partial(contextvars.copy_context().run, condition)
        if not check():
            future = loop.create_future()
            loop._conditions[future] = check
            await future
    else:
        while not condition():
            await asyncio.sleep(0.001)
