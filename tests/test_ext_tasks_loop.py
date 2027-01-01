"""The order in which a tasks.loop is started, stopped, cancelled, restarted, changed and fails.

specs/tasks-loop has a model of these orders. The section titles below are the names of the bugs in its README.
The clock is virtual, so a loop that runs once a day is tested in no time.
"""

from __future__ import annotations

import asyncio
import datetime
import gc
import sys
import threading
import weakref

import pytest

from discord.ext import commands, tasks
from fakes import clock
from fakes.clock import settle

HOUR = 3600
START = datetime.datetime(2030, 1, 1, 7, tzinfo=datetime.timezone.utc)


def run(scenario):
    """Runs a scenario on virtual time. The clock starts at 07:00 UTC."""

    async def main():
        loop = asyncio.get_running_loop()
        loop.late = 1e-5  # like a real loop. If timers were exactly on time, a time= loop would run again without end
        try:
            await scenario(loop)
        finally:
            # clock.run() cancels what is left. A loop that restarts itself would never end
            patch.setattr(tasks.Loop, 'restart', lambda self: None)

    with pytest.MonkeyPatch.context() as patch:
        clock.run(main(), wall_start=START.timestamp(), patch_datetime=True)


def error_of(job):
    """The error that ended the last run of a loop. If nobody reads it, asyncio reports it and the test fails."""
    return str(job.get_task().exception())


def at(hour):
    return datetime.time(hour=hour)


# Behavior that is documented or intended, and has to stay


def test_a_slow_body_is_caught_up():
    # Commit f1ac2580 describes exactly this schedule.
    async def scenario(loop):
        ran = []

        @tasks.loop(seconds=5)
        async def job():
            ran.append(round(loop.time()))
            if len(ran) <= 2:
                await asyncio.sleep(30)

        job.start()
        await asyncio.sleep(66)
        assert ran[:3] == [0, 30, 60] and ran.count(60) == 11 and ran[-1] == 65

    run(scenario)


def test_restart_of_a_finished_loop_does_nothing():
    async def scenario(loop):
        ran = []

        @tasks.loop(seconds=5, count=1)
        async def job():
            ran.append(1)

        job.start()
        await asyncio.sleep(60)
        job.restart()
        await asyncio.sleep(60)
        assert ran == [1]

    run(scenario)


def test_cancel_interrupts_after_loop_of_a_finished_loop():
    async def scenario(loop):
        seen = []

        @tasks.loop(seconds=5, count=1)
        async def job():
            pass

        @job.after_loop
        async def after():
            seen.append('start')
            await asyncio.sleep(10)
            seen.append('end')

        job.start()
        await asyncio.sleep(6)
        job.cancel()
        await settle()
        assert not job.is_running() and seen == ['start']

    run(scenario)


def test_the_last_iteration_is_followed_by_one_interval():
    # Commit ef9bb79e put the sleep before the exit check on purpose.
    async def scenario(loop):
        ended = []

        @tasks.loop(seconds=50, count=1)
        async def job():
            pass

        @job.after_loop
        async def after():
            ended.append(round(loop.time()))

        job.start()
        await asyncio.sleep(100)
        assert ended == [50]

    run(scenario)


def test_a_self_cancel_reaches_after_loop_when_the_body_never_awaits_again():
    # asyncio throws at the next await that suspends. Here that await is in after_loop.
    async def scenario(loop):
        seen = []

        @tasks.loop(time=at(8), count=1)
        async def job():
            job.cancel()

        @job.after_loop
        async def after():
            seen.append(job.is_being_cancelled())
            await asyncio.sleep(1)
            seen.append('end')

        job.start()
        await asyncio.sleep(7200)
        assert seen == [False] and job.get_task().cancelled()

    run(scenario)


def test_after_loop_is_skipped_when_before_loop_did_not_finish():
    # Like `with`: no cleanup for a setup that did not complete.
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
            seen.append(1)

        job.start()
        await settle()
        job.cancel()
        await settle()
        assert not job.is_running() and not seen

    run(scenario)


def test_cancel_ends_a_loop_that_restarts_itself_in_after_loop():
    async def scenario(loop):
        ran = []

        @tasks.loop(seconds=5, count=1)
        async def job():
            ran.append(1)

        @job.after_loop
        async def after():
            job.restart()
            await asyncio.sleep(0)

        job.start()
        await asyncio.sleep(12)
        assert len(ran) == 3 and job.is_running()
        job.cancel()
        await settle()
        assert not job.is_running()

    run(scenario)


def test_cogs_have_their_own_loop_and_can_be_collected():
    async def scenario(loop):
        class Cog(commands.Cog):
            def __init__(self):
                self.ran = []
                self.job.start('started')

            async def cog_unload(self):
                self.job.cancel()

            @tasks.loop(seconds=5)
            async def job(self, arg):
                self.ran.append(arg)

        first, second = Cog(), Cog()
        await settle()
        first.job.restart('restarted')
        await settle()
        assert first.ran == ['started', 'restarted'] and second.ran == ['started']
        assert first.job is not second.job

        await first.cog_unload()
        await second.cog_unload()
        await settle()
        refs = [weakref.ref(first), weakref.ref(second)]
        del first, second
        gc.collect()
        assert [ref() for ref in refs] == [None, None]

    run(scenario)


def test_restart_goes_through_an_overridden_start():
    async def scenario(loop):
        started, ran = [], []

        class MyLoop(tasks.Loop):
            def start(self, *args, **kwargs):
                started.append(args)
                return super().start(*args, **kwargs)

        async def body(arg):
            ran.append(arg)

        missing = tasks.MISSING
        job = MyLoop(body, seconds=5, minutes=0, hours=0, time=missing, count=None, reconnect=True, name=None)
        job.start(1)
        await settle()
        job.restart(2)
        await settle()
        assert started == [(1,), (2,)] and ran == [1, 2]
        job.cancel()

    run(scenario)


# StaleCancelled, StaleCount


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
        assert error_of(job) == 'cleanup failed'

        job.start()
        await settle()
        job.cancel()
        await settle()
        assert not job.is_running() and not flag_when_idle, 'cancel() is ignored for ever'
        assert error_of(job) == 'cleanup failed'

    run(scenario)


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
        assert error_of(job) == 'cleanup failed'

        fail = False
        ran.clear()
        job.start()
        await asyncio.sleep(1000)
        assert len(ran) == 2, f'count=2, but the second run did {len(ran)} iterations and is_running={job.is_running()}'

    run(scenario)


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
        assert error_of(job) == 'cleanup failed'
        job.start()
        await settle()
        assert len(ran) == 2, 'the second run ended without running the body'

    run(scenario)


# RetryWaits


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


# DoubleRestart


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


# RestartOutlivesCancel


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


# RestartLost


def test_restart_works_while_being_cancelled():
    async def scenario(loop):
        ran, cleaned_up = [], []

        @tasks.loop(seconds=5)
        async def job():
            ran.append(loop.time())

        @job.after_loop
        async def after():
            await asyncio.sleep(1)
            cleaned_up.append(1)

        job.start()
        await settle()
        job.cancel()
        await settle()
        assert job.is_running()  # after_loop is still cleaning up
        ran.clear()
        job.restart()
        await asyncio.sleep(60)
        assert ran, 'restart() did nothing: the loop is dead'
        assert cleaned_up, 'restart() interrupted after_loop'

    run(scenario)


def test_restart_from_another_thread_while_being_cancelled_does_not_raise():
    async def scenario(loop):
        @tasks.loop(seconds=5)
        async def job():
            pass

        @job.after_loop
        async def after():
            await asyncio.sleep(1)

        job.start()
        await settle()
        job.cancel()
        await settle()
        assert job.is_being_cancelled()
        errors = []

        def other_thread():
            try:
                job.restart()
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(target=other_thread)
        thread.start()
        thread.join()
        assert not errors

    run(scenario)


# StaleStop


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


def test_stop_does_not_leak_when_cancelled_in_before_loop():
    async def scenario(loop):
        ran = []

        @tasks.loop(seconds=5)
        async def job():
            ran.append(loop.time())

        @job.before_loop
        async def before():
            await asyncio.sleep(10)

        job.start()
        await asyncio.sleep(1)
        job.stop()
        job.cancel()
        await settle()
        assert not job.is_running() and not ran

        job.start()
        await asyncio.sleep(11)
        assert ran, 'the second run ended without running the body, though nobody stopped it'

    run(scenario)


def test_stop_does_not_leak_into_a_restart_in_before_loop():
    async def scenario(loop):
        ran = []

        @tasks.loop(seconds=5)
        async def job(arg):
            ran.append(arg)

        @job.before_loop
        async def before():
            await asyncio.sleep(10)

        job.start('old')
        await asyncio.sleep(1)
        job.stop()
        job.restart('restarted')
        await asyncio.sleep(11)
        assert ran == ['restarted'], 'the restarted run ended without running the body'

    run(scenario)


def test_stop_does_not_leak_when_before_loop_raises():
    async def scenario(loop):
        ran = []
        fail = True

        @tasks.loop(seconds=5)
        async def job():
            ran.append(loop.time())

        @job.before_loop
        async def before():
            if fail:
                job.stop()
                raise ValueError('setup failed')

        job.start()
        await settle()
        assert not job.is_running() and not ran
        assert error_of(job) == 'setup failed'

        fail = False
        job.start()
        await settle()
        assert ran, 'the second run ended without running the body, though nobody stopped it'

    run(scenario)


# StopExtraRun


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


@pytest.mark.parametrize('kwargs', [{'seconds': 5}, {'time': at(8)}], ids=['relative', 'explicit'])
def test_stop_during_the_backoff_still_retries_the_failed_iteration(kwargs):
    # The docs of stop() promise this.
    async def scenario(loop):
        ran = []
        network_up = False

        @tasks.loop(**kwargs)
        async def job():
            ran.append(loop.time())
            if not network_up:
                raise OSError('network down')

        job.start()
        await asyncio.sleep(HOUR + 30)
        assert ran and job.is_running()
        job.stop()
        network_up = True
        before = len(ran)
        await asyncio.sleep(25 * HOUR)
        assert len(ran) == before + 1, f'{len(ran) - before} runs after stop(), expected the one retry'
        assert not job.is_running()

    run(scenario)


# ChangeSkipsIteration


def test_change_interval_from_another_loop_with_the_same_time():
    async def scenario(loop):
        ran = []

        @tasks.loop(time=at(8))
        async def worker():
            ran.append(round(loop.time() / HOUR, 2))

        @tasks.loop(time=at(8))
        async def controller():
            worker.change_interval(time=at(8))

        controller.start()
        worker.start()
        await asyncio.sleep(95 * HOUR)  # 08:00 comes four times
        assert ran == [1.0, 25.0, 49.0, 73.0], f'the worker ran {ran} hours after the start'

    run(scenario)


@pytest.mark.parametrize('offset', [-1e-7, 5e-6], ids=['before the timer', 'after the timer'])
@pytest.mark.parametrize('kind', ['relative', 'explicit', 'explicit, first iteration'])
def test_change_interval_at_the_moment_of_an_iteration_does_not_skip_it(kind, offset):
    # The clock has reached the time of the iteration, but the loop has not woken up yet.
    async def scenario(loop):
        ran = []

        @tasks.loop(**({'hours': 1} if kind == 'relative' else {'time': at(8)}))
        async def job():
            ran.append(round(loop.time() / HOUR, 2))

        def change():
            if kind == 'relative':
                job.change_interval(hours=6)
            else:
                job.change_interval(time=[at(8), at(14)])

        job.start()
        when = 25 if kind == 'explicit' else 1
        loop.call_at(when * HOUR + offset, change)
        await asyncio.sleep((when + 7) * HOUR)
        expected = [when, when + 6] if kind == 'explicit, first iteration' else [when - 24, when, when + 6]
        if kind == 'relative':
            expected[0] = 0
        assert ran == expected, f'the body ran {ran} hours after the start'

    run(scenario)


def test_change_interval_after_a_timer_that_fired_early_does_not_skip_the_iteration():
    async def scenario(loop):
        ran = []

        @tasks.loop(hours=1)
        async def job():
            ran.append(round(loop.time() / HOUR, 2))

        job.start()
        await settle()
        loop.wall_offset = -0.001  # the date falls behind a little
        loop.call_at(HOUR + 5e-6, lambda: job.change_interval(hours=6))
        await asyncio.sleep(8 * HOUR)
        assert ran == [0.0, 1.0, 7.0], f'the body ran {ran} hours after the start'

    run(scenario)


@pytest.mark.parametrize('kind', ['relative', 'explicit'])
def test_change_interval_in_the_body_applies_to_the_next_iteration(kind):
    # The timer that woke up the loop for this iteration is over. It must not count as one that is about to do so.
    async def scenario(loop):
        ran = []

        @tasks.loop(**({'hours': 1} if kind == 'relative' else {'time': at(8)}))
        async def job():
            ran.append(round(loop.time() / HOUR, 2))
            if ran == [0.0, 1.0]:
                job.change_interval(hours=3)
            elif ran == [1.0]:
                job.change_interval(time=at(14))

        job.start()
        await asyncio.sleep(8 * HOUR)
        expected = [0.0, 1.0, 4.0, 7.0] if kind == 'relative' else [1.0, 7.0]
        assert ran == expected, f'the body ran {ran} hours after the start'

    run(scenario)


# ChangeIgnored


def test_change_interval_before_the_first_explicit_iteration():
    async def scenario(loop):
        ran = []

        @tasks.loop(time=at(20))
        async def job():
            ran.append(round(loop.time() / HOUR, 2))

        job.start()
        await settle()
        job.change_interval(time=at(9))
        await asyncio.sleep(3 * HOUR)
        assert ran, f'09:00 has passed, but the loop still waits for the old time: {job.next_iteration}'
        assert ran == [2.0], f'the body ran {ran} hours after the start'

    run(scenario)


@pytest.mark.parametrize('ran_before', [False, True], ids=['first run', 'second run'])
def test_switching_to_an_interval_before_the_first_iteration_runs_the_body_at_once(ran_before):
    # A new loop with an interval does that, too.
    async def scenario(loop):
        ran = []

        @tasks.loop(time=at(8))
        async def job():
            ran.append(round(loop.time() / HOUR, 2))

        job.start()
        if ran_before:
            await asyncio.sleep(2 * HOUR)
            job.cancel()
            await settle()
            job.start()
            ran.clear()
        await settle()
        now = round(loop.time() / HOUR, 2)
        job.change_interval(hours=5)
        await asyncio.sleep(6 * HOUR)
        assert ran == [now, now + 5], f'the body ran at {ran}, the interval changed at {now}'

    run(scenario)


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


# ChangeBurst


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


def test_a_slow_body_that_switches_from_times_to_an_interval_does_not_cause_a_burst():
    # 09:00 passes during the body. That is one missed iteration, not one for each minute since.
    async def scenario(loop):
        ran = []

        @tasks.loop(time=[at(8), at(9)])
        async def job():
            ran.append(loop.time())
            if len(ran) == 1:
                await asyncio.sleep(2 * HOUR)
                job.change_interval(minutes=1)

        job.start()
        await asyncio.sleep(3 * HOUR + 30)
        assert len(ran) == 2, f'{len(ran) - 1} iterations in 30 s with a 60 s interval'

    run(scenario)


def test_a_slow_body_is_caught_up_also_when_it_sets_its_interval():
    async def scenario(loop):
        ran = []

        @tasks.loop(seconds=5)
        async def job():
            ran.append(round(loop.time()))
            if len(ran) <= 2:
                await asyncio.sleep(30)
            job.change_interval(seconds=5)

        job.start()
        await asyncio.sleep(66)
        assert ran[:3] == [0, 30, 60] and ran.count(60) == 11 and ran[-1] == 65, ran

    run(scenario)


# BeforeErrorHidden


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
        assert seen == [job.get_task().exception()]

    run(scenario)


# AfterErrorHidden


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
        assert seen == [job.get_task().exception()]

    run(scenario)


# CancelInError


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


# YieldOutsideTry


def test_after_loop_runs_when_before_loop_cancels_the_loop():
    async def scenario(loop):
        async def after_calls(**kwargs):
            seen = []

            @tasks.loop(**kwargs)
            async def job():
                seen.append('body')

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


# EagerStart: with asyncio.eager_task_factory, before_loop runs inside of start(), and the loop didn't know its task yet


def run_eager(scenario):
    async def main(loop):
        loop.set_task_factory(asyncio.eager_task_factory)
        await scenario(loop)

    if sys.version_info < (3, 12):
        pytest.skip('asyncio.eager_task_factory is new in Python 3.12')
    run(main)


@pytest.mark.parametrize('waits', [False, True])
@pytest.mark.parametrize('schedule', [{'seconds': 5}, {'time': at(9)}], ids=['seconds', 'time'])
@pytest.mark.parametrize('method', ['stop', 'cancel'])
def test_stop_and_cancel_in_an_eager_before_loop(method, schedule, waits):
    async def scenario(loop):
        ran = []

        @tasks.loop(**schedule)
        async def job():
            ran.append('body')

        @job.before_loop
        async def before():
            getattr(job, method)()
            if waits:
                await asyncio.sleep(0)

        @job.after_loop
        async def after():
            ran.append('after')

        job.start()
        await asyncio.sleep(3 * HOUR)
        assert not job.is_running()
        # As without eager tasks: a cancellation that arrives in before_loop ends the run there
        assert ran == ([] if method == 'cancel' and waits else ['after'])
        assert job.get_task().cancelled() == (method == 'cancel')

    run(scenario)
    run_eager(scenario)


def test_stop_in_the_before_loop_of_a_second_eager_run():
    """The loop still has the task of its first run then, which is over."""

    async def scenario(loop):
        ran = []

        @tasks.loop(seconds=5, count=1)
        async def job():
            ran.append('body')

        @job.before_loop
        async def before():
            if ran:
                job.stop()

        job.start()
        await asyncio.sleep(60)
        first = job.get_task()
        assert first.done() and ran == ['body']
        job.start()
        await asyncio.sleep(60)
        assert job.get_task() is not first and not job.is_running()
        assert ran == ['body']

    run(scenario)
    run_eager(scenario)


def test_start_in_an_eager_before_loop():
    async def scenario(loop):
        runs = []

        @tasks.loop(seconds=5)
        async def job():
            pass

        @job.before_loop
        async def before():
            runs.append(asyncio.current_task())
            if len(runs) == 1:
                with pytest.raises(RuntimeError, match='already launched'):
                    job.start()

        task = job.start()
        await settle()
        assert runs == [task] and job.is_running()
        job.cancel()
        await settle()
        assert task.cancelled() and not job.is_running()

    run(scenario)
    run_eager(scenario)


def test_restart_in_an_eager_before_loop():
    async def scenario(loop):
        ran = []

        @tasks.loop(seconds=5, count=1)
        async def job(number):
            ran.append(number)

        @job.before_loop
        async def before():
            if not ran:
                ran.append('before')
                job.restart(2)

        job.start(1)
        await asyncio.sleep(20)
        assert ran == ['before', 2]

    run(scenario)
    run_eager(scenario)


def test_eager_before_loop_that_fails():
    async def scenario(loop):
        seen = []

        @tasks.loop(seconds=5)
        async def job():
            seen.append('body')

        @job.before_loop
        async def before():
            if 'error' not in seen:
                raise ValueError('no')

        @job.error
        async def on_error(error):
            seen.append('error')
            job.restart()

        first = job.start()
        await settle()
        assert seen == ['error', 'body'] and str(first.exception()) == 'no'
        job.cancel()

    run(scenario)
    run_eager(scenario)
