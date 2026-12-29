"""Behavior that looked like a bug but is documented, intended, or plain asyncio. All of these pass."""

import asyncio
import datetime
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from discord.ext import tasks  # noqa: E402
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
