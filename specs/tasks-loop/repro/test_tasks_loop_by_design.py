"""Behavior that looked like a bug but is documented, intended, or plain asyncio, and behavior a fix must keep.

All of these pass on the current code and with proposed-fix.patch.
"""

import asyncio
import datetime
import gc
import os
import sys
import weakref

sys.path.insert(0, os.path.dirname(__file__))

from discord.ext import commands, tasks  # noqa: E402
from vclock import run, settle  # noqa: E402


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

        @tasks.loop(time=datetime.time(hour=8), count=1)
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
