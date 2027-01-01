"""4608 combinations of two method calls, too slow for every run of the test suite. From the root of the repository:

    python -m pytest specs/tasks-loop/combinations.py

The parts, one for each kind of loop and hook, without and with asyncio.eager_task_factory, are independent.
`-k "lazy-relative-body"` runs one of them.
"""

import asyncio
import datetime
import gc
import itertools
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'tests'))

from discord.ext import tasks  # noqa: E402
from fakes import clock  # noqa: E402
from fakes.clock import settle  # noqa: E402

HOUR = 3600
START = datetime.datetime(2030, 1, 1, 7, tzinfo=datetime.timezone.utc)


async def steps(number):
    for _ in range(number):
        await asyncio.sleep(0)


async def until(condition, hours):
    """Waits until the condition holds, or for at least some hours."""
    waited, pause = 0, 1
    while not condition() and waited < hours * HOUR:
        await asyncio.sleep(pause)
        waited += pause
        pause *= 2


async def one(loop, kind, hook, late, first, second, delay):
    """The hook calls the first method before or after (`late`) an await. Other code calls the second one a few steps later.

    Whatever they did, the loop must then still obey: cancel() ends it, no flag is left over, after_loop ran once for
    each finished before_loop, start() works, and asyncio logged nothing.
    """
    used = False
    reached = asyncio.Event()
    entered, left, ran = [], [], []
    job = tasks.loop(**({'seconds': 5} if kind == 'relative' else {'time': datetime.time(hour=8)}))

    def call(method):
        if method == 'relative':
            return job.change_interval(seconds=7)
        if method == 'explicit':
            return job.change_interval(time=datetime.time(hour=9))
        try:
            getattr(job, method)()
        except RuntimeError:
            assert method == 'start'

    async def user(name):
        nonlocal used
        for place in (False, True):
            if (name, place) == (hook, late) and not used:
                used = True
                reached.set()
                call(first)
            if not place:
                await asyncio.sleep(0)

    @job
    async def job():
        ran.append(1)
        await user('body')
        if hook == 'error' and not used:
            raise ValueError

    @job.before_loop
    async def before():
        await user('before')
        entered.append(1)

    @job.after_loop
    async def after():
        left.append(1)
        await user('after')

    @job.error
    async def error(exc):
        await user('error')

    job.start()
    if hook == 'after':
        await steps(3)
        job.stop()
    await asyncio.wait_for(reached.wait(), 25 * HOUR)
    await steps(delay)
    if second:
        used = True  # the second call is the newest request
        call(second)
        if second == 'restart' and job.is_running():
            before_restart = len(ran)
            await until(lambda: len(ran) > before_restart, 50)
            assert len(ran) > before_restart, 'restart() was lost'
    used = True
    await settle()
    job.cancel()
    await settle()
    assert not job.is_running(), 'cancel() was lost'
    assert not job.is_being_cancelled() and job.current_loop == 0, 'a flag was left over'
    assert len(entered) == len(left), f'before_loop finished {len(entered)} times, after_loop ran {len(left)} times'
    ran.clear()
    job.start()
    await settle()
    await until(lambda: ran, 25 if job.time else 0)
    assert ran, 'the next run did not run the body'
    job.cancel()
    await settle()
    assert not job.is_running()
    # a task that failed also logs 'Task exception was never retrieved', which is right
    callbacks = [e['message'] for e in loop.errors if 'callback' in e['message']]
    assert not callbacks, callbacks[0]


@pytest.mark.parametrize('hook', ['before', 'body', 'after', 'error'])
@pytest.mark.parametrize('kind', ['relative', 'explicit'])
@pytest.mark.parametrize('tasks_are', ['lazy', 'eager'])
def test_every_method_from_every_hook(tasks_are, kind, hook):
    if tasks_are == 'eager' and sys.version_info < (3, 12):
        pytest.skip('asyncio.eager_task_factory is new in Python 3.12')

    async def scenario():
        loop = asyncio.get_running_loop()
        loop.late = 1e-5  # like a real loop
        if tasks_are == 'eager':
            loop.set_task_factory(asyncio.eager_task_factory)
        problems = {}
        for case in itertools.product(
            (False, True),
            ('start', 'stop', 'cancel', 'restart', 'relative', 'explicit'),
            (None, 'stop', 'cancel', 'restart'),
            range(6),
        ):
            try:
                await one(loop, kind, hook, *case)
            except AssertionError as exc:
                problems.setdefault(str(exc).split('\n')[0][:120], []).append(case)
            loop.errors.clear()
        gc.collect()  # the last tasks that failed also report it now, see one()
        loop.errors.clear()
        assert not problems, {message: (len(found), found[0]) for message, found in problems.items()}

    clock.run(scenario(), wall_start=START.timestamp(), patch_datetime=True)
