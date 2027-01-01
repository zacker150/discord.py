import asyncio
import concurrent.futures
import contextlib
import contextvars
import datetime
import math
import os
import socket
import sys
import threading
import time
from typing import Any

import discord
import pytest
from discord.ext import tasks
from hypothesis import given, settings, strategies as st

from fakes.clock import EndlessLoop, FakeClockLoop, Hang, ThreadClock, UnsafeJump, fake_clock, run, settle, skip, until, wall

fuzz = settings(max_examples=1000 if os.getenv('FAKES_LONG') else 40, deadline=None, derandomize=True)


@pytest.fixture(scope='module')
def oracle_loop():
    loop = asyncio.SelectorEventLoop()
    try:
        yield loop
    finally:
        loop.close()


@fuzz
@given(st.lists(st.tuples(st.integers(0, 5000), st.booleans()), unique_by=lambda item: item[0]))
def test_asyncio_order(oracle_loop, program):
    async def trace():
        loop = asyncio.get_running_loop()
        base = loop.time()
        events = []
        done = loop.create_future()
        for micros, cancel in program:
            h = loop.call_at(base + micros / 1e6, events.append, micros)
            if cancel:
                h.cancel()
        loop.call_at(base + 0.006, done.set_result, None)
        await done
        return events

    oracle = oracle_loop.run_until_complete(trace())
    assert run(trace()) == oracle == sorted(t for t, c in program if not c)


@fuzz
@given(st.floats(0, 1e12), st.lists(st.floats(0, 1e12), min_size=1))
def test_exact_deadlines(start, delays):
    async def trace():
        loop = asyncio.get_running_loop()
        result = []
        for delay in delays:
            loop.call_later(delay, lambda: result.append(loop.time()))
        await until(lambda: len(result) == len(delays))
        return result

    assert run(trace(), start=start) == sorted(start + d for d in delays)


@fake_clock
async def test_adjacent_deadlines():
    loop = asyncio.get_running_loop()
    deadlines = [0.25, 0.25 + 2**-54, 1.0, 1.0 + 2**-52]
    seen = []
    for t in deadlines:
        loop.call_at(t, lambda: seen.append(loop.time()))
    await until(lambda: len(seen) == len(deadlines))
    assert seen == deadlines


def test_hang():
    async def stuck():
        loop = asyncio.get_running_loop()
        loop.call_later(100, pytest.fail).cancel()
        try:
            await asyncio.Event().wait()
        finally:
            assert loop.time() == 0

    with pytest.raises(Hang):
        run(asyncio.sleep(math.inf))
    with pytest.raises(Hang):
        run(stuck())
    with pytest.raises(Hang):
        run(until(lambda: False))


@pytest.mark.parametrize('restarts', [False, True])
def test_endless_loop(monkeypatch, restarts):
    monkeypatch.setattr(FakeClockLoop, 'endless', 1000)

    async def spinning():
        while not restarts:
            await asyncio.sleep(0)

    def start(_=None):
        asyncio.get_running_loop().create_task(spinning()).add_done_callback(start)

    async def scenario():
        await asyncio.sleep(5)
        start()
        await asyncio.sleep(100)

    with pytest.raises(EndlessLoop, match=r'1000 turns at 5.0 s.*spinning'):
        run(scenario())


def test_long_runs(monkeypatch):
    monkeypatch.setattr(FakeClockLoop, 'endless', 1000)

    async def scenario():
        loop = asyncio.get_running_loop()
        for turn in range(5000):
            await asyncio.sleep(turn % 500 == 0)
        for _ in range(5):
            for _ in range(400):
                await asyncio.sleep(0)
            skip(1)
        job = loop.run_in_executor(None, threading.Event().wait, 0.2)
        turns = 0
        while not job.done():
            await asyncio.sleep(0)
            turns += 1
        assert turns > 1000

    run(scenario())


def test_dates_of_a_decorated_test():
    async def trace():
        start = discord.utils.utcnow().timestamp()
        await asyncio.sleep(7)
        return start, time.time() - discord.utils.utcnow().timestamp()

    assert fake_clock(patch_datetime=True, wall_start=1e9)(trace)() == (1e9, 0)
    assert fake_clock(trace)()[0] > 1.7e9 + 7


@fake_clock
async def test_turns():
    loop = asyncio.get_running_loop()
    events = []

    def one():
        events.append('a')
        loop.call_soon(loop.call_soon, events.append, 'b')

    with pytest.raises(ValueError):
        loop.call_at(math.nan, one)
    loop.call_soon(one)
    loop.call_later(300, events.append, 'c')
    await settle()
    assert events == ['a', 'b'] and loop.time() == 0
    await until(lambda: 'c' in events)
    assert loop.time() == 300
    for delay in [-1, math.nan, math.inf]:
        with pytest.raises(ValueError):
            skip(delay)


def test_cleanup_and_patches():
    saved = time.monotonic, time.perf_counter, time.time
    context = contextvars.ContextVar('test', default='old')
    closed = []

    async def wait():
        try:
            await asyncio.sleep(30)
            closed.append('finished without cancellation')
        finally:
            closed.append('task')

    async def trace():
        context.set('new')
        loop = asyncio.get_running_loop()
        asyncio.create_task(wait())
        await asyncio.sleep(3)
        assert time.monotonic() == time.perf_counter() == loop.time() == 3
        assert time.time() == 1700000003
        return loop

    assert run(trace()).is_closed()
    assert context.get() == 'old'
    assert closed == ['task']
    assert saved == (time.monotonic, time.perf_counter, time.time)


@pytest.mark.skipif(sys.version_info < (3, 10), reason='discord.py requires Python 3.10')
def test_datetime():
    import discord.utils

    real = discord.utils.datetime

    async def trace():
        loop = asyncio.get_running_loop()
        assert isinstance(loop, FakeClockLoop)
        loop.wall_offset = 5
        await asyncio.sleep(7)
        return discord.utils.utcnow()

    assert run(trace(), patch_datetime=True) == datetime.datetime.fromtimestamp(1700000012, datetime.timezone.utc)
    assert discord.utils.datetime is real


@pytest.mark.parametrize('failure', ['callback', 'task', 'cleanup'])
def test_unhandled(failure):
    retained = []

    def fail():
        raise LookupError('background')

    async def worker():
        try:
            if failure == 'cleanup':
                await asyncio.sleep(100)
        finally:
            fail()

    async def trace():
        if failure == 'callback':
            asyncio.get_running_loop().call_soon(fail)
        else:
            retained.append(asyncio.create_task(worker()))
        await settle()

    with pytest.raises(AssertionError, match='background'):
        run(trace())
    assert run(asyncio.sleep(0, result=7)) == 7


@fake_clock
async def test_thread_wakes_selector():
    loop = asyncio.get_running_loop()
    assert isinstance(loop, FakeClockLoop)
    gate = threading.Event()
    ready = loop.create_future()
    original = loop._select

    def select(timeout):
        if timeout is None:
            gate.set()
        return original(timeout)

    loop._select = select

    def worker():
        gate.wait()
        loop.call_soon_threadsafe(ready.set_result, 42)

    thread = threading.Thread(target=worker)
    with loop.external():
        thread.start()
        loop.call_later(60, pytest.fail)
        assert await ready == 42
        thread.join()
    assert loop.time() == 0
    assert await loop.run_in_executor(None, lambda *args: 3) == 3


def test_socket_guard():
    async def active():
        loop = asyncio.get_running_loop()
        loop.add_reader(reader, reader.recv, 1)
        try:
            with pytest.raises(UnsafeJump):
                skip(1)
            await asyncio.sleep(1)
        finally:
            loop.remove_reader(reader)

    reader, writer = socket.socketpair()
    with reader, writer, pytest.raises(UnsafeJump):
        run(active())


def test_real_skip():
    async def trace():
        loop = asyncio.get_running_loop()
        started = loop.time()
        done = loop.create_future()
        loop.call_later(60, done.set_result, True)
        skip(10)
        skip(51)
        assert await done
        assert loop.time() >= started + 61

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(trace())
    finally:
        loop.close()


def test_thread_clock():
    clock = ThreadClock()
    with pytest.raises(ValueError):
        clock.sleep(-1)
    threads = [threading.Thread(target=clock.sleep, args=(i,)) for i in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert clock.monotonic() == sum(range(20))
    clock.before_sleep = lambda _: (_ for _ in ()).throw(InterruptedError())
    with pytest.raises(InterruptedError):
        clock.sleep(1)
    assert clock.monotonic() == sum(range(20))


def test_task_lifetime():
    import gc
    import weakref

    async def probe():
        class Owner:
            pass

        value = Owner()
        ref = weakref.ref(value)
        task = asyncio.create_task(asyncio.sleep(0, result=value))
        await task
        del task, value
        await settle()
        gc.collect()
        assert ref() is None

    run(probe())


def test_direct_task():
    async def fail():
        raise RuntimeError('direct')

    async def main():
        task = asyncio.Task(fail())
        await asyncio.sleep(0)
        return task

    with pytest.raises(AssertionError, match='direct'):
        run(main())


def test_cleanup_waves():
    spawned = []
    closed = []

    async def cleanup():
        try:
            await asyncio.sleep(100)
        finally:
            spawned.append(asyncio.create_task(asyncio.sleep(100)))

    async def stream():
        try:
            yield 1
        finally:
            closed.append(True)
            spawned.append(asyncio.create_task(asyncio.sleep(100)))

    async def main():
        gen = stream()
        await gen.__anext__()
        asyncio.create_task(cleanup())
        await asyncio.sleep(0)
        return gen

    async def task_only():
        asyncio.create_task(cleanup())
        await asyncio.sleep(0)

    run(task_only())
    assert len(spawned) == 1 and spawned.pop().cancelled()
    gen = run(main())
    assert getattr(gen, 'ag_frame') is None and closed == [True]
    assert len(spawned) == 2 and all(t.cancelled() for t in spawned)


def test_clock_options():
    saved = time.monotonic, time.time, time.perf_counter

    async def scenario():
        assert time.time() == 1234
        skip(20)
        assert time.monotonic() == 20 and time.time() == 1254
        loop = asyncio.get_running_loop()
        assert isinstance(loop, FakeClockLoop)
        with loop.external(), pytest.raises(UnsafeJump):
            skip(1)

    async def real():
        assert saved == (time.monotonic, time.time, time.perf_counter)

    run(scenario(), wall_start=1234)
    run(real(), patch_time=False)
    clock = ThreadClock(lambda seconds: pytest.fail('unexpected hook'))
    clock.sleep(0)


def test_settle_and_context():
    async def main():
        loop = asyncio.get_running_loop()
        var = contextvars.ContextVar('x', default='root')
        seen = []
        ctx = contextvars.copy_context()
        ctx.run(var.set, 'explicit')
        loop.call_later(0, lambda: seen.append(var.get()), context=ctx)
        await asyncio.wait_for(asyncio.gather(settle(), settle()), 1)
        assert seen == ['explicit']
        var.set('task')

        def check():
            seen.append(var.get())
            return len(seen) == 3

        await until(check)
        assert seen == ['explicit', 'task', 'task']

        def error():
            if seen:
                seen.clear()
                return False
            raise LookupError

        with pytest.raises(LookupError):
            await until(error)

    asyncio.run(main())
    run(main())


def test_clock_precision():
    async def main():
        loop = asyncio.get_running_loop()
        original = loop.time
        with pytest.raises(ValueError, match='resolution'):
            skip(1e20)
        assert original == loop.time

    asyncio.run(main())


@fake_clock
async def test_worker_timers_and_cancellation():
    loop = asyncio.get_running_loop()

    def worker():
        return asyncio.run_coroutine_threadsafe(asyncio.sleep(0.003, result=42), loop).result(timeout=5)

    assert await loop.run_in_executor(None, worker) == 42
    started, release = threading.Event(), threading.Event()

    def block():
        started.set()
        release.wait()

    future = loop.run_in_executor(None, block)
    try:
        assert started.wait(5)
        future.cancel()
        await asyncio.sleep(0)
        with pytest.raises(UnsafeJump):
            skip(10)
    finally:
        release.set()


def test_independent_wakeups(monkeypatch):
    monkeypatch.setattr(socket, 'socketpair', lambda: pytest.fail('unnecessary self-pipe'))
    a, b = FakeClockLoop(), FakeClockLoop()
    try:
        a.call_soon_threadsafe(lambda: None)
        assert a._wake.is_set() and not b._wake.is_set()
        a.close()
        assert not b._wake.is_set()
        run(asyncio.sleep(1))
    finally:
        a.close()
        b.close()


@fake_clock
async def test_executor_delivery(monkeypatch):
    loop = asyncio.get_running_loop()
    assert isinstance(loop, FakeClockLoop)
    gate, release = threading.Event(), threading.Event()
    post = loop.call_soon_threadsafe

    def intercept(callback, *args, **kwargs):
        handle = post(callback, *args, **kwargs)
        if callback == loop._workers.discard:
            release.wait(5)
        return handle

    monkeypatch.setattr(loop, 'call_soon_threadsafe', intercept)
    with concurrent.futures.ThreadPoolExecutor() as pool:
        future = loop.run_in_executor(pool, lambda *args: gate.wait())
        gate.set()
        try:
            assert await future
        finally:
            release.set()


@fake_clock
async def test_job_finishes_during_registration(monkeypatch):
    loop = asyncio.get_running_loop()
    assert isinstance(loop, FakeClockLoop)
    gate, posting, release = threading.Event(), threading.Event(), threading.Event()
    wrap, post, select = asyncio.wrap_future, loop.call_soon_threadsafe, loop._select
    owner = threading.current_thread()

    def register(job, **kwargs):
        wrapped = wrap(job, **kwargs)
        gate.set()
        assert posting.wait(5)
        return wrapped

    def intercept(callback, *args, **kwargs):
        if threading.current_thread() is not owner:
            posting.set()
            release.wait(5)
        return post(callback, *args, **kwargs)

    def wait(timeout):
        if timeout is None:
            release.set()
        return select(timeout)

    monkeypatch.setattr(asyncio, 'wrap_future', register)
    monkeypatch.setattr(loop, 'call_soon_threadsafe', intercept)
    monkeypatch.setattr(loop, '_select', wait)
    try:
        assert await loop.run_in_executor(None, lambda *args: gate.wait(5))
    finally:
        release.set()


@pytest.mark.parametrize('turns', range(4))
def test_running_finalizers(turns):
    seen = []
    spawned = []

    async def stream(label):
        try:
            yield 1
        finally:
            seen.append(label)
            await asyncio.sleep(0.001)
            if label == 'outer':
                nested = stream('inner')
                await nested.__anext__()
                del nested
            spawned.append(asyncio.create_task(asyncio.sleep(100)))
            seen.append(label + ' closed')

    async def main():
        gen = stream('outer')
        await gen.__anext__()
        del gen
        for _ in range(turns):
            await asyncio.sleep(0)

    run(main())
    assert seen == ['outer', 'outer closed', 'inner', 'inner closed']
    assert len(spawned) == 2 and all(task.cancelled() for task in spawned)


def test_existing_finalizer_child():
    async def main(events):
        async def stream():
            try:
                yield
            finally:
                events.append('closing')
                await asyncio.create_task(asyncio.sleep(0.001))
                events.append('closed')

        gen = stream()
        await gen.__anext__()
        del gen
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    for runner in (asyncio.run, run):
        events = []
        runner(main(events))
        assert events == ['closing']


@pytest.mark.parametrize('keep', [False, True])
def test_stalled_finalizer(keep):
    async def stream():
        try:
            yield 1
        finally:
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                sock.close()

    async def main():
        gen = stream()
        await gen.__anext__()
        loops.append(asyncio.get_running_loop())
        return gen if keep else None

    loops = []
    with socket.socket() as sock:
        with pytest.raises(Hang, match='cleanup.*stream'):
            run(main())
        assert sock.fileno() == -1
        assert loops[0].is_closed() and not asyncio.all_tasks(loops[0])


@fake_clock
async def test_predicate_context():
    var = contextvars.ContextVar('var', default='caller')

    def immediate():
        var.set('changed')
        return True

    await until(immediate)
    assert var.get() == 'caller'

    def later():
        if var.get() == 'caller':
            var.set('private')
            return False
        return var.get() == 'private'

    await until(later)
    assert var.get() == 'caller'


def test_pipe_registration(monkeypatch):
    reader, writer = socket.socketpair()
    loop = FakeClockLoop()
    with reader, writer:
        try:
            loop.add_reader(reader, lambda: None)
            with monkeypatch.context() as patch:

                def fail(*args):
                    raise OSError('registration failed')

                patch.setattr(loop, '_add_reader', fail)
                with pytest.raises(OSError, match='registration failed'):
                    loop._select(0.001)
            assert getattr(loop, '_ssock').fileno() == getattr(loop, '_csock').fileno() == -1
            writer.send(b'x')
            assert loop._select(0.1)
            assert loop._pipe
        finally:
            loop.close()


def test_sticky_errors():
    async def main():
        loop = asyncio.get_running_loop()
        loop.call_exception_handler({'message': 'first error'})
        await asyncio.create_task(asyncio.sleep(0))

    with pytest.raises(AssertionError, match='first error'):
        run(main())


def test_initial_state_and_nested_promises():
    async def main():
        loop = asyncio.get_running_loop()
        assert isinstance(loop, FakeClockLoop)
        assert not loop._scheduled
        with loop.external():
            with loop.external():
                pass
            with pytest.raises(UnsafeJump):
                skip(10)

    with contextlib.closing(FakeClockLoop(start=2)) as loop:
        loop.run_until_complete(main())


@fake_clock
async def test_due_and_ready():
    loop = asyncio.get_running_loop()
    var = contextvars.ContextVar('test', default='missing')
    context = contextvars.copy_context()
    context.run(var.set, 'explicit')
    seen = []
    loop.call_soon(lambda: seen.append(var.get()), context=context)
    await settle()
    assert seen == ['explicit']
    loop.call_later(0, seen.append, 'due')
    await settle()
    assert seen == ['explicit', 'due']


def test_real_drain_and_offset():
    async def main():
        loop = asyncio.get_running_loop()
        seen = []

        def chain(n):
            if n:
                loop.call_soon(chain, n - 1)
            else:
                seen.append(True)

        loop.call_soon(chain, 10)
        await settle()
        assert seen == [True]
        before = time.monotonic()
        skip(10)
        now = loop.time()
        assert before + 10 <= now <= time.monotonic() + 10

    asyncio.run(main())


def test_settle_while_a_task_polls():
    async def poll():
        while True:
            await asyncio.sleep(0.002)

    async def main():
        loop: Any = asyncio.get_running_loop()
        loop._clock_resolution = 1 / 64  # As on Windows before Python 3.13
        polling = asyncio.create_task(poll())
        await asyncio.sleep(0)  # It sleeps now. Before that, settle() could still return
        await asyncio.wait_for(settle(), 10)
        assert loop._clock_resolution == 1 / 64
        polling.cancel()

    asyncio.run(main())


def test_skip_while_another_task_settles():
    async def main():
        loop: Any = asyncio.get_running_loop()
        loop._clock_resolution = 1 / 64
        settling = asyncio.create_task(settle())
        await asyncio.sleep(0)
        await asyncio.sleep(0)  # It waits for an idle loop now, with a finer resolution
        assert loop._clock_resolution < 1 / 64
        before = loop.time()
        skip(365 * 24 * 3600)
        assert loop.time() - before >= 365 * 24 * 3600
        await asyncio.wait_for(settling, 10)
        assert loop._clock_resolution == 1 / 64

    asyncio.run(main())


@pytest.mark.parametrize('keep', [False, True])
def test_generator_failures(keep):
    async def stream(label):
        try:
            yield
        finally:
            await asyncio.sleep(0.01)
            pytest.fail(label)

    async def main():
        generators = [stream('first'), stream('second')]
        for gen in generators:
            await gen.__anext__()
        return generators if keep else None

    with pytest.raises(AssertionError) as caught:
        run(main())
    assert isinstance(caught.value.__cause__, pytest.fail.Exception)
    assert sorted(str(error['exception']) for error in caught.value.args[0]) == ['first', 'second']


@pytest.mark.parametrize('owner', ['retained', 'idle', 'finite', 'heartbeat'])
def test_interdependent_cleanup(owner):
    seen = []

    async def main():
        released = asyncio.Event()

        async def reader():
            try:
                yield
            finally:
                await released.wait()
                seen.append('finished')

        async def writer():
            try:
                yield
            finally:
                released.set()

        async def background():
            try:
                if owner != 'idle':
                    while owner == 'heartbeat' or len(seen) < 1000:
                        await asyncio.sleep(20)
                        seen.append('tick')
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                released.set()

        gen = reader()
        await gen.__anext__()
        if owner == 'retained':
            resource = writer()
            await resource.__anext__()
        else:
            resource = asyncio.create_task(background())
            await asyncio.sleep(0)
        del gen
        return resource

    run(main())
    assert seen == ['finished']


@pytest.mark.parametrize('error', [ValueError, KeyboardInterrupt, asyncio.CancelledError])
def test_primary_failure(error):
    async def child():
        try:
            await asyncio.Event().wait()
        finally:
            raise RuntimeError('cleanup')

    async def main():
        task = asyncio.create_task(child())
        await asyncio.sleep(0)
        assert not task.done()
        raise error('primary')

    with pytest.raises(error) as caught:
        run(main())
    if error is not asyncio.CancelledError:
        assert caught.value.args == ('primary',)
    assert isinstance(caught.value.__cause__, AssertionError)
    assert isinstance(caught.value.__cause__.__cause__, RuntimeError)


@fake_clock
async def test_completed_executor():
    class Immediate(concurrent.futures.Executor):
        def submit(self, fn, /, *args, **kwargs):
            job = concurrent.futures.Future()
            if fn is pytest.fail:
                job.cancel()
            else:
                try:
                    job.set_result(fn(*args, **kwargs))
                except Exception as exc:
                    job.set_exception(exc)
            return job

    loop = asyncio.get_running_loop()
    with Immediate() as pool:
        assert await loop.run_in_executor(pool, int, '3') == 3
        skip(1)
        with pytest.raises(ValueError):
            await loop.run_in_executor(pool, int, 'bad')
        skip(1)
        with pytest.raises(asyncio.CancelledError):
            await loop.run_in_executor(pool, pytest.fail)
        skip(1)
    assert loop.time() == 3


_OPERATIONS = ['task', 'gather', 'nested', 'shield', 'wait', 'as_completed', 'wait_for']
if sys.version_info >= (3, 11):
    _OPERATIONS.extend(['group', 'timeout'])


async def _flush(mode, events):
    async def send():
        events.append('send')
        await asyncio.sleep(0.0001)
        events.append('sent')

    if mode == 'task':
        await asyncio.create_task(send())
    elif mode == 'gather':
        await asyncio.gather(send())
    elif mode == 'nested':
        await asyncio.gather(asyncio.gather(send()))
    elif mode == 'shield':
        await asyncio.shield(send())
    elif mode == 'wait':
        task = asyncio.create_task(send())
        await asyncio.wait([task])
        task.result()
    elif mode == 'as_completed':
        for future in asyncio.as_completed([send()]):
            await future
    elif mode == 'wait_for':
        await asyncio.wait_for(send(), 1)
    elif mode == 'group':
        async with getattr(asyncio, 'TaskGroup')() as group:
            group.create_task(send())
    elif mode == 'timeout':
        async with getattr(asyncio, 'timeout')(1):
            await asyncio.create_task(send())
    elif mode == 'thread':
        loop = asyncio.get_running_loop()

        def worker():
            asyncio.run_coroutine_threadsafe(send(), loop).result(timeout=5)

        await loop.run_in_executor(None, worker)
    else:
        raise AssertionError(mode)


@pytest.mark.parametrize('mode', _OPERATIONS + ['thread'])
def test_retained_flush(mode):
    events = []

    async def stream():
        try:
            yield
        finally:
            await _flush(mode, events)
            pytest.fail('flush invariant')

    async def main():
        gen = stream()
        await gen.__anext__()
        return gen

    with pytest.raises(AssertionError) as caught:
        run(main())
    assert isinstance(caught.value.__cause__, pytest.fail.Exception)
    assert events == ['send', 'sent']


def test_background_context_manager():
    events = []

    @contextlib.asynccontextmanager
    async def session():
        try:
            yield
        finally:
            await asyncio.sleep(0)
            events.append('closed')

    async def worker():
        async with session():
            await asyncio.Event().wait()

    async def main():
        task = asyncio.create_task(worker())
        await asyncio.sleep(0)
        return task

    assert run(main()).cancelled()
    assert events == ['closed']


@pytest.mark.parametrize('observe', [True, False])
def test_completion_callback(observe):
    events = []

    def done(task):
        events.append('done')
        if observe:
            assert isinstance(task.exception(), ValueError)
        else:
            pytest.fail('not released')

    async def worker():
        try:
            await asyncio.Event().wait()
        finally:
            asyncio.get_running_loop().call_soon(events.append, 'soon')
            if observe:
                raise ValueError('observed')

    async def main():
        task = asyncio.create_task(worker())
        task.add_done_callback(done)
        await asyncio.sleep(0)
        return task

    if observe:
        run(main())
    else:
        with pytest.raises(AssertionError, match='not released'):
            run(main())
    assert events == ['soon', 'done']


@pytest.mark.skipif(sys.version_info < (3, 10), reason='discord.py requires Python 3.10')
def test_view_store_shutdown():
    import discord
    from discord.ui.view import ViewStore

    async def main():
        store = ViewStore(discord.Client(intents=discord.Intents.none())._connection)
        task = asyncio.create_task(asyncio.sleep(60))
        store.add_task(task)
        await asyncio.sleep(0)
        return store

    assert not getattr(run(main()), '_ViewStore__tasks')


def test_ready_cleanup_heartbeat():
    events = []

    async def heartbeat():
        try:
            while True:
                await asyncio.sleep(0)
        finally:
            events.append('stopped')

    async def worker():
        try:
            await asyncio.Event().wait()
        finally:
            asyncio.create_task(heartbeat())

    async def main():
        loop = asyncio.get_running_loop()
        loop.call_later(1, pytest.fail)
        asyncio.create_task(worker())
        await asyncio.sleep(0)

    run(main())
    assert events == ['stopped']


def test_last_ready_callback():
    events = []

    async def main():
        loop = asyncio.get_running_loop()
        loop.call_soon(lambda: loop.call_soon(lambda: loop.call_soon(events.append, 'ready')))
        loop.call_later(1, pytest.fail)

    run(main())
    assert events == ['ready']


@pytest.mark.parametrize('runner', [asyncio.run, run])
def test_overdue_timer(runner):
    events = []

    async def main():
        loop = asyncio.get_running_loop()
        loop.call_soon(loop.call_later, 0, events.append, 'late')

    runner(main())
    assert events == ['late']


@pytest.mark.parametrize('runner', [asyncio.run, run])
def test_cleanup_waits_for_peers(runner):
    events = []

    async def worker():
        try:
            await asyncio.Event().wait()
        finally:
            peers = asyncio.all_tasks() - {asyncio.current_task()}
            events.append(len(peers))
            if peers:
                await asyncio.wait(peers)
            events.append('closed')

    async def main():
        task = asyncio.create_task(worker())
        await asyncio.sleep(0)
        return task

    assert runner(main()).cancelled()
    assert events == [0, 'closed']


def test_interrupted_cleanup():
    async def worker():
        try:
            await asyncio.Event().wait()
        finally:
            raise KeyboardInterrupt

    async def main():
        task = asyncio.create_task(worker())
        await asyncio.sleep(0)
        return asyncio.get_running_loop(), task

    loops = []

    async def scenario():
        loops.append((await main())[0])

    with pytest.raises(KeyboardInterrupt):
        run(scenario())
    assert loops[0].is_closed() and not asyncio.all_tasks(loops[0])


def test_explicit_cause():
    async def stream():
        try:
            yield
        finally:
            raise RuntimeError('cleanup')

    async def main():
        gen = stream()
        await gen.__anext__()
        raise ValueError('main') from LookupError('source')

    with pytest.raises(ValueError, match='main') as caught:
        run(main())
    assert isinstance(caught.value.__cause__, LookupError)
    assert isinstance(caught.value.__context__, AssertionError)
    assert isinstance(caught.value.__context__.__cause__, RuntimeError)


async def _owner(kind, modes, events):
    loop = asyncio.get_running_loop()
    closed = asyncio.Event()

    async def cleanup():
        events.append('closing')
        if kind == 'cancelled':
            # The caller has cancelled once. The runner cancels again.
            await asyncio.Event().wait()
        for mode in modes:
            await _flush(mode, events)
        events.append('closed')
        loop.call_soon(events.append, 'soon')
        closed.set()

    async def stream():
        try:
            yield
        finally:
            await cleanup()

    async def worker():
        if kind == 'context':
            async with contextlib.asynccontextmanager(stream)():
                await asyncio.Event().wait()
        else:
            try:
                await asyncio.Event().wait()
            finally:
                if kind == 'dropped':
                    gen = stream()
                    await gen.__anext__()
                    del gen
                    await closed.wait()
                else:
                    await cleanup()

    if kind == 'retained':
        gen = stream()
        await gen.__anext__()
        return gen
    task = asyncio.create_task(worker())
    task.add_done_callback(lambda _: events.append('done'))
    await asyncio.sleep(0)
    if kind == 'cancelled':
        task.cancel()
        await asyncio.sleep(0)
    return task


@fuzz
@given(
    st.lists(
        st.tuples(
            st.sampled_from(['task', 'retained', 'dropped', 'context', 'cancelled']),
            st.lists(st.sampled_from(_OPERATIONS), min_size=1, max_size=3),
        ),
        min_size=1,
        max_size=4,
    )
)
def test_asyncio_shutdown(program):
    async def main(traces):
        return [await _owner(kind, modes, trace) for (kind, modes), trace in zip(program, traces)]

    # Different owners race. Check every event in order within each owner.
    expected = [[] for _ in program]
    actual = [[] for _ in program]
    asyncio.run(main(expected))
    run(main(actual))
    assert actual == expected


def test_wall():
    """Real sockets and timers go on while the wall clock stands still."""
    now = 1700000000.0

    async def scenario():
        nonlocal now
        done = asyncio.Event()

        async def answer(reader, writer):
            writer.write(await reader.readline())
            writer.close()
            done.set()

        server = await asyncio.start_server(answer, '127.0.0.1', 0)
        with wall(lambda: now):
            start = time.monotonic()
            for seconds in (0, 60, -30):
                now += seconds
                assert time.time() == now == discord.utils.utcnow().timestamp()
            reader, writer = await asyncio.open_connection(*server.sockets[0].getsockname())
            writer.write(b'hello\n')
            assert await asyncio.wait_for(reader.readline(), 10) == b'hello\n'
            await done.wait()
            writer.close()
            await asyncio.sleep(0.05)
            assert time.monotonic() > start and time.time() == now
        server.close()
        await server.wait_closed()

    asyncio.run(scenario())
    assert time.time() > 1700000030
    assert discord.utils.datetime is datetime


def test_late_timers():
    """The daily loop runs again and again if its timer fires on time, since the date is then not past it."""
    runs = []

    async def scenario():
        loop = asyncio.get_running_loop()
        loop.late = 1e-5

        @tasks.loop(time=datetime.time(8, tzinfo=datetime.timezone.utc))
        async def job():
            runs.append(discord.utils.utcnow())

        job.start()
        await asyncio.sleep(50 * 3600)
        job.cancel()
        return loop.time()

    start = datetime.datetime(2030, 1, 1, 7, tzinfo=datetime.timezone.utc)
    end = run(scenario(), wall_start=start.timestamp(), patch_datetime=True)
    assert end == pytest.approx(50 * 3600 + 1e-5, abs=1e-9)
    assert [(at.day, at.hour, at.minute, at.second) for at in runs] == [(1, 8, 0, 0), (2, 8, 0, 0), (3, 8, 0, 0)]
