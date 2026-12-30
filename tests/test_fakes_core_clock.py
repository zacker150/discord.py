import asyncio
import contextvars
import datetime
import math
import os
import socket
import sys
import threading
import time

import pytest
from hypothesis import given, settings, strategies as st

from fakes.clock import FakeClockLoop, Hang, ThreadClock, UnsafeJump, fake_clock, run, settle, skip, until

fuzz = settings(max_examples=1000 if os.getenv('FAKES_LONG') else 40, deadline=None, derandomize=True)


@fuzz
@given(st.lists(st.tuples(st.integers(0, 5000), st.booleans()), unique_by=lambda item: item[0]))
def test_asyncio_order(program):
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

    real = asyncio.SelectorEventLoop()
    try:
        oracle = real.run_until_complete(trace())
    finally:
        real.close()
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
