"""One test per bug in ../README.md. Each asserts the CORRECT behavior, so it fails on the current code.

`xfail(strict=True)` turns that into a check: the run is green only while every bug still reproduces.
Use `--runxfail` to see the actual failures. Remove a marker when its bug is fixed.
"""

import asyncio
import datetime
import itertools
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from discord.ext import tasks  # noqa: E402
from vclock import run, settle  # noqa: E402

HOUR = 3600


def bug(name):
    return pytest.mark.xfail(strict=True, raises=AssertionError, reason=name)


def at(hour):
    return datetime.time(hour=hour)


@bug('StaleStop')
def test_stop_does_not_leak_when_cancelled_before_the_first_step():
    async def scenario(loop):
        ran = []

        @tasks.loop(seconds=5)
        async def job():
            ran.append(loop.time())

        job.start()
        job.stop()
        job.cancel()
        await settle()
        assert not job.is_running() and not ran

        job.start()
        await settle()
        assert ran, 'the second run ended without running the body, though nobody stopped it'

    run(scenario)


@bug('StaleStop')
def test_stop_does_not_leak_when_after_loop_raises():
    async def scenario(loop):
        ran = []

        @tasks.loop(seconds=5)
        async def job():
            ran.append(loop.time())
            if len(ran) == 1:
                job.stop()

        @job.after_loop
        async def after():
            if len(ran) == 1:
                raise ValueError('cleanup failed')

        job.start()
        await settle()
        assert not job.is_running() and len(ran) == 1
        job.start()
        await settle()
        assert len(ran) == 2, 'the second run ended without running the body'

    run(scenario)


@bug('StaleCount')
def test_count_is_exact_after_after_loop_raised():
    async def scenario(loop):
        ran = []
        fail = True

        @tasks.loop(seconds=5, count=2)
        async def job():
            ran.append(loop.time())

        @job.after_loop
        async def after():
            if fail:
                raise ValueError('cleanup failed')

        job.start()
        await asyncio.sleep(60)
        assert not job.is_running() and len(ran) == 2

        fail = False
        ran.clear()
        job.start()
        await asyncio.sleep(1000)
        assert len(ran) == 2, f'count=2, but the second run did {len(ran)} iterations and is_running={job.is_running()}'

    run(scenario)


@bug('StaleCancelled')
def test_cancel_works_after_after_loop_raised_during_a_cancel():
    async def scenario(loop):
        @tasks.loop(seconds=5)
        async def job():
            pass

        @job.after_loop
        async def after():
            raise ValueError('cleanup failed')

        job.start()
        await settle()
        job.cancel()
        await settle()
        assert not job.is_running()
        flag_when_idle = job.is_being_cancelled()

        job.start()
        await settle()
        job.cancel()
        await settle()
        assert not job.is_running() and not flag_when_idle, 'cancel() is ignored for ever'

    run(scenario)


@bug('StopExtraRun')
@pytest.mark.parametrize('kwargs', [{'hours': 24}, {'time': at(8)}], ids=['relative', 'explicit'])
def test_stop_while_sleeping_runs_no_more_iterations(kwargs):
    async def scenario(loop):
        ran = []

        @tasks.loop(**kwargs)
        async def job():
            ran.append(loop.time())

        job.start()
        await asyncio.sleep(2 * HOUR)  # asleep between iterations
        before = len(ran)
        job.stop()
        assert job.next_iteration is None  # the library itself says there is no next iteration
        await asyncio.sleep(48 * HOUR)
        assert not job.is_running()
        assert len(ran) == before, 'the body ran again after stop()'

    run(scenario)


@bug('RetryWaits')
def test_a_handled_error_is_retried_after_the_backoff():
    async def scenario(loop):
        ran = []

        @tasks.loop(time=at(8))
        async def job():
            ran.append(loop.time())
            if len(ran) == 1:
                raise OSError('network down')

        job.start()
        await asyncio.sleep(30 * HOUR)
        hours = [round(t / HOUR, 2) for t in ran]
        # first run 1h after the start (08:00), retry within 2 s, next run at 08:00 the day after
        assert hours == [1.0, 1.0, 25.0], f'the body ran {hours} hours after the start'

    run(scenario)


@bug('ChangeIgnored')
def test_change_interval_before_the_first_explicit_iteration():
    async def scenario(loop):
        ran = []

        @tasks.loop(time=at(20))
        async def job():
            ran.append(loop.time())

        job.start()
        await settle()
        job.change_interval(time=at(9))
        await asyncio.sleep(3 * HOUR)
        assert ran, f'09:00 has passed, but the loop still waits for the old time: {job.next_iteration}'

    run(scenario)


@bug('ChangeBurst')
def test_a_shorter_interval_does_not_cause_a_burst():
    async def scenario(loop):
        ran = []

        @tasks.loop(hours=24)
        async def job():
            ran.append(loop.time())

        job.start()
        await asyncio.sleep(12 * HOUR)
        ran.clear()
        job.change_interval(seconds=60)
        await asyncio.sleep(30)
        assert len(ran) <= 1, f'{len(ran)} iterations in 30 s with a 60 s interval'

    run(scenario)


@bug('ChangeBurst')
def test_the_last_iteration_of_an_old_run_does_not_cause_a_burst():
    async def scenario(loop):
        ran = []

        @tasks.loop(seconds=60)
        async def job():
            ran.append(loop.time())

        job.start()
        await settle()
        job.cancel()
        await asyncio.sleep(12 * HOUR)
        job.change_interval(time=at(8))
        ran.clear()
        job.start()
        await settle()
        job.change_interval(seconds=60)
        await asyncio.sleep(30)
        assert len(ran) <= 1, f'{len(ran)} iterations in 30 s with a 60 s interval'

    run(scenario)


@bug('BeforeErrorHidden')
def test_an_error_in_before_loop_is_reported():
    async def scenario(loop):
        seen = []

        @tasks.loop(seconds=5)
        async def job():
            pass

        @job.before_loop
        async def before():
            raise ValueError('setup failed')

        @job.error
        async def error(exc):
            seen.append(exc)

        job.start()
        await settle()
        assert not job.is_running()
        assert seen and job.failed(), f'error handler calls: {seen}, failed(): {job.failed()}'

    run(scenario)


@bug('YieldOutsideTry')
def test_after_loop_runs_when_before_loop_cancels_the_loop():
    async def scenario(loop):
        async def after_calls(**kwargs):
            seen = []

            @tasks.loop(**kwargs)
            async def job():
                pass

            @job.before_loop
            async def before():
                job.cancel()

            @job.after_loop
            async def after():
                seen.append(job.is_being_cancelled())

            job.start()
            await settle()
            assert not job.is_running()
            return seen

        assert await after_calls(time=at(8)) == [True]
        assert await after_calls(seconds=5) == [True], 'after_loop runs for time=, but not for seconds='

    run(scenario)


@bug('AfterErrorHidden')
def test_an_error_in_after_loop_is_reported():
    async def scenario(loop):
        seen = []

        @tasks.loop(seconds=5, count=1)
        async def job():
            pass

        @job.after_loop
        async def after():
            raise ValueError('cleanup failed')

        @job.error
        async def error(exc):
            seen.append(exc)

        job.start()
        await asyncio.sleep(60)
        assert not job.is_running()
        assert seen and job.failed(), f'error handler calls: {seen}, failed(): {job.failed()}'

    run(scenario)


@bug('CancelInError')
def test_after_loop_knows_about_a_cancel_during_the_error_handler():
    async def scenario(loop):
        seen = []

        @tasks.loop(seconds=5)
        async def job():
            raise ValueError

        @job.error
        async def error(exc):
            await asyncio.sleep(100)

        @job.after_loop
        async def after():
            seen.append(job.is_being_cancelled())

        job.start()
        await settle()
        job.cancel()
        await settle()
        assert job.get_task().cancelled()
        assert seen == [True], f'is_being_cancelled() in after_loop: {seen}'

    run(scenario)


@bug('CancelInError')
def test_cancel_during_the_error_handler_beats_a_restart_in_after_loop():
    async def scenario(loop):
        ran = []

        @tasks.loop(seconds=5)
        async def job():
            ran.append(loop.time())
            if len(ran) == 1:
                raise ValueError

        @job.error
        async def error(exc):
            await asyncio.sleep(100)

        @job.after_loop
        async def after():
            job.restart()

        job.start()
        await settle()
        job.cancel()
        await settle()
        assert not job.is_running(), 'the loop restarted itself, though it was cancelled'

    run(scenario)


@bug('RestartLost')
def test_restart_works_while_being_cancelled():
    async def scenario(loop):
        ran = []

        @tasks.loop(seconds=5)
        async def job():
            ran.append(loop.time())

        @job.after_loop
        async def after():
            await asyncio.sleep(1)

        job.start()
        await settle()
        job.cancel()
        await settle()
        assert job.is_running()  # after_loop is still cleaning up
        ran.clear()
        job.restart()
        await asyncio.sleep(60)
        assert ran, 'restart() did nothing: the loop is dead'

    run(scenario)


@bug('DoubleRestart')
def test_the_last_of_two_restarts_wins():
    async def scenario(loop):
        ran = []

        @tasks.loop(seconds=5)
        async def job(arg):
            ran.append(arg)

        job.start('old')
        await settle()
        ran.clear()
        job.restart('first')
        job.restart('second')
        await settle()
        assert ran == ['second'] and not loop.errors, f'ran with {ran}; asyncio logged {loop.errors}'

    run(scenario)


@bug('DoubleRestart')
def test_start_between_the_end_of_the_task_and_the_restart():
    async def scenario(loop):
        ran = []

        @tasks.loop(seconds=5)
        async def job(arg):
            ran.append(arg)

        task = job.start('old')
        await settle()
        ran.clear()
        task.add_done_callback(lambda _: job.start('mine'))  # registered first, so called first
        job.restart('restarted')
        await settle()
        assert ran == ['mine'] and not loop.errors, f'ran with {ran}; asyncio logged {loop.errors}'

    run(scenario)


@bug('RestartOutlivesCancel')
@pytest.mark.parametrize('method', ['cancel', 'stop'])
def test_cancel_or_stop_after_restart_wins(method):
    async def scenario(loop):
        ran = []

        @tasks.loop(seconds=5)
        async def job():
            ran.append(loop.time())

        job.start()
        await settle()
        ran.clear()
        job.restart()
        getattr(job, method)()
        await asyncio.sleep(60)
        assert not ran and not job.is_running(), f'the loop still runs: {len(ran)} iterations since {method}()'

    run(scenario)


@bug('several')
def test_every_method_from_every_hook():
    """Each hook calls each method, before or after an await, while other code calls a second one a few steps later.

    Whatever they did, the loop must then still obey: cancel() ends it, no flag is left over, after_loop ran once
    for each finished before_loop, start() works, and asyncio logged nothing.
    """

    async def one(loop, kind, hook, late, first, second, delay):
        used = False
        entered, left, ran = [], [], []
        job = tasks.loop(**({'seconds': 5} if kind == 'relative' else {'time': at(8)}))

        def call(method):
            if method == 'relative':
                return job.change_interval(seconds=7)
            if method == 'explicit':
                return job.change_interval(time=at(9))
            try:
                getattr(job, method)()
            except RuntimeError:
                assert method == 'start'

        async def user(name):
            nonlocal used
            for place in (False, True):
                if (name, place) == (hook, late) and not used:
                    used = True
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
            await settle(3)
            job.stop()
        if kind == 'explicit':
            await asyncio.sleep(25 * HOUR)
        await settle(delay)
        if second:
            used = True  # the second call is the newest request
            call(second)
            alive = job.is_running()
            if second == 'restart' and alive:
                before_restart = len(ran)
                await asyncio.sleep(50 * HOUR if kind == 'explicit' or first == 'explicit' else 60)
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
        await asyncio.sleep(25 * HOUR if job.time else 0)
        await settle()
        assert ran, 'the next run did not run the body'
        job.cancel()
        await settle()
        assert not job.is_running()
        # a task that failed also logs 'Task exception was never retrieved', which is right
        callbacks = [e['message'] for e in loop.errors if 'callback' in e['message']]
        assert not callbacks, callbacks[0]

    async def scenario(loop):
        cases = itertools.product(
            ('relative', 'explicit'),
            ('before', 'body', 'after', 'error'),
            (False, True),
            ('start', 'stop', 'cancel', 'restart', 'relative', 'explicit'),
            (None, 'stop', 'cancel', 'restart'),
            range(6),
        )
        problems = {}
        for case in cases:
            try:
                await one(loop, *case)
            except AssertionError as exc:
                problems.setdefault(str(exc).split('\n')[0][:120], []).append(case)
                loop.errors.clear()
        assert not problems, {message: (len(found), found[0]) for message, found in problems.items()}

    run(scenario)
