"""One test per bug in ../README.md. Each asserts the CORRECT behavior, so it fails on the current code.

`xfail(strict=True)` turns that into a check: the run is green only while every bug still reproduces.
Use `--runxfail` to see the actual failures. Remove a marker when its bug is fixed.
"""

import asyncio
import datetime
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

        job.start()
        await settle()
        job.cancel()
        await settle()
        assert not job.is_running(), 'cancel() is ignored for ever'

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


@bug('BeforeOutsideTry')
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


@bug('BeforeOutsideTry')
def test_after_loop_runs_when_cancelled_during_before_loop():
    async def scenario(loop):
        seen = []

        @tasks.loop(seconds=5)
        async def job():
            pass

        @job.before_loop
        async def before():
            await asyncio.sleep(100)

        @job.after_loop
        async def after():
            seen.append(job.is_being_cancelled())

        job.start()
        await settle()
        job.cancel()
        await settle()
        assert not job.is_running()
        assert seen == [True], 'after_loop did not run'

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
