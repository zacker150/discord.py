"""The task that runs a command is cancelled. See HidesCancel in specs/command-concurrency and CommandSwallows in
specs/tasks-loop.
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from discord.ext import commands, tasks

from fakes.clock import settle
from test_ext_commands_end_to_end import Bot as HybridBot, defer, discord_with, text_and_slash
from test_ext_commands_help import ONE, logged_in

pytestmark = pytest.mark.asyncio


async def make_bot():
    """A bot with "!root leaf". Both callbacks wait."""
    bot = await logged_in()
    bot.log = []

    @bot.group()
    @commands.max_concurrency(1)
    async def root(ctx):
        bot.log.append('root')
        await wait(ctx)

    @root.command()
    @commands.max_concurrency(1)
    async def leaf(ctx):
        bot.log.append('leaf')
        await wait(ctx)

    async def wait(ctx):
        bot.ctx = ctx
        if ctx.command.name in bot.hold:
            await asyncio.Event().wait()

    @bot.after_invoke
    async def after(ctx):
        limiter = ctx.command._max_concurrency
        bot.log.append(f'after {ctx.command} {ctx.command_failed} {bool(limiter and limiter._mapping)}')

    @bot.event
    async def on_command_completion(ctx):
        bot.log.append('completion')

    bot.hold = {'root'}
    return bot


async def end(bot, job):
    """Also if commands swallow the cancellation. Then it has to arrive between two of them."""
    bot.hold.clear()
    while job.is_running():
        job.cancel()
        await asyncio.sleep(0)
    bot.log.clear()


@pytest.mark.parametrize('name', ['root', 'leaf'])
async def test_who_runs_the_command_is_told(name):
    """A cancelled callback of a group was followed by its subcommand, and the use counted as completed."""
    bot = await make_bot()
    bot.hold = {name}
    task = asyncio.create_task(bot.use(ONE, '!root leaf'))
    await settle()
    task.cancel()
    await asyncio.wait([task])
    await settle()
    assert task.cancelled()
    before = [] if name == 'root' else ['root', 'after root False False']
    full = 'root' if name == 'root' else 'root leaf'
    # The clean-up is done, the slot first. There is no completion, and no error
    assert bot.log == [*before, name, f'after {full} True False']
    assert bot.ctx.command_failed and bot.errors == []


async def test_end_of_the_program():
    """asyncio.run() cancels each task once, and waits for it. The subcommand began after that, so the program went on."""
    bot = await make_bot()
    bot.hold = {'root', 'leaf'}
    task = bot._schedule_event(bot.use, 'on_message', ONE, '!root leaf')
    await settle()
    task.cancel()
    done, _ = await asyncio.wait([task], timeout=1)
    task.cancel()
    await asyncio.wait([task])
    assert done


async def test_time_limit_for_a_command():
    """asyncio tells its own cancellation from others by the CancelledError that arrives. None did, so it reported success."""
    bot = await make_bot()
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(bot.use(ONE, '!root'), 0.01)


async def test_cancelled_loop_ends():
    """It ran the command again and again, and only ended if it was cancelled outside of a command."""
    bot = await make_bot()
    message = (await bot.context(ONE, '!root')).message

    @tasks.loop()
    async def job():
        await bot.process_commands(message)
        bot.log.append('still here')

    @job.after_loop
    async def after():
        bot.log.append(f'after loop {job.is_being_cancelled()}')

    job.start()
    await settle()
    job.cancel()
    await settle()
    running, log = job.is_running(), bot.log[:]
    await end(bot, job)
    assert not running
    assert log == ['root', 'after root True False', 'after loop True']


async def test_restarted_loop_starts_again():
    """The restart waited for the end of the run that had swallowed it."""
    bot = await make_bot()

    @tasks.loop()
    async def job(text):
        bot.log.append(text)
        await bot.use(ONE, '!root')

    job.start('first')
    await settle()
    job.restart('second')
    await settle()
    log = bot.log[:]
    await end(bot, job)
    assert log == ['first', 'root', 'after root True False', 'second', 'root']


@pytest.mark.parametrize('catches', [False, True])
async def test_loop_ends_if_its_command_awaits_a_cancelled_task(catches, caplog):
    """The loop can't tell this from its own cancellation, as with any other code in a loop."""
    bot = await make_bot()
    other = asyncio.create_task(asyncio.sleep(3600))

    @bot.command()
    async def waits(ctx):
        try:
            await other
        except asyncio.CancelledError:
            if not catches:
                raise

    @tasks.loop(count=2)
    async def job():
        bot.log.append('run')
        await bot.use(ONE, '!waits')

    task = job.start()
    await settle()
    other.cancel()
    await asyncio.wait([task])
    assert bot.log.count('run') == (2 if catches else 1)
    assert not job.is_running() and not job.failed() and caplog.records == [] and bot.errors == []


@pytest.mark.parametrize('where', ['command', 'cog', 'command in a cog with a handler'])
async def test_cancelled_error_handler(where):
    bot = await make_bot()
    waits = asyncio.Event()

    async def handler(*args):
        waits.set()
        await asyncio.Event().wait()

    async def other(*args):
        bot.log.append('handler of the cog')

    class Cog(commands.Cog):
        if where != 'command':
            cog_command_error = handler if where == 'cog' else other

        @commands.command()
        async def broken(self, ctx):
            raise ValueError

        if where != 'cog':
            broken.error(handler)

    await bot.add_cog(Cog())
    task = asyncio.create_task(bot.use(ONE, '!broken'))
    await asyncio.wait_for(waits.wait(), 5)
    task.cancel()
    await asyncio.wait([task])
    await settle()
    assert task.cancelled()
    assert 'handler of the cog' not in bot.log
    # The command did fail before that, so this is reported as before
    assert [type(error) for _, error in bot.errors] == [commands.CommandInvokeError]


@pytest.mark.parametrize('error', [commands.BadArgument, ValueError])
async def test_failing_after_hook_does_not_replace_the_cancellation(error, caplog):
    """Bot.invoke would take a CommandError for that of the command, and return."""
    bot = await make_bot()

    @bot.after_invoke
    async def after(ctx):
        raise error('broken hook')

    task = asyncio.create_task(bot.use(ONE, '!root'))
    await settle()
    task.cancel()
    await asyncio.wait([task])
    await settle()
    assert task.cancelled() and bot.errors == []
    (record,) = caplog.records
    assert record.name == 'discord.ext.commands.core' and 'broken hook' in record.exc_text

    # Without a cancellation it is an error, as always
    bot.hold = set()
    try:
        await bot.use(ONE, '!root')
    except ValueError:
        assert error is ValueError
    else:
        await settle()
        assert [type(e) for _, e in bot.errors] == [commands.BadArgument]


@pytest.mark.parametrize('cancelled', ['the use', 'another task'])
async def test_command_of_a_message_logs_nothing(cancelled, caplog):
    """on_message is an event, and a cancelled event ends quietly."""
    caplog.set_level(logging.INFO)
    bot = await make_bot()
    other = asyncio.create_task(asyncio.sleep(3600))

    @bot.command()
    async def waits(ctx):
        bot.log.append('waits')
        await other

    message = (await bot.context(ONE, '!waits')).message
    task = bot._schedule_event(bot.on_message, 'on_message', message)
    await settle()
    (task if cancelled == 'the use' else other).cancel()
    await asyncio.wait([task])
    await settle()
    assert bot.log[0] == 'waits' and 'completion' not in bot.log
    assert not task.cancelled() and task.exception() is None
    assert bot.errors == [] and caplog.records == []


async def test_command_that_awaits_a_cancelled_task():
    """The callback cannot go on, and nobody can tell whose cancellation it was. So it is the same as if the use was
    cancelled, as everywhere in asyncio. A command that wants something else catches CancelledError.
    """
    bot = await make_bot()
    other = asyncio.create_task(asyncio.sleep(3600))

    @bot.group()
    @commands.max_concurrency(1)
    async def outer(ctx):
        try:
            await other
        except asyncio.CancelledError:
            bot.log.append('told')
            if not bot.hold:
                return
            raise

    @outer.command()
    @commands.max_concurrency(1)
    async def inner(ctx):
        bot.log.append('inner')

    other.cancel()
    with pytest.raises(asyncio.CancelledError):
        await bot.use(ONE, '!outer inner')
    await settle()
    assert bot.log == ['told', 'after outer True False'] and bot.errors == []

    bot.hold = set()
    bot.log.clear()
    await bot.use(ONE, '!outer inner')
    await settle()
    assert bot.log == ['told', 'after outer False False', 'inner', 'after outer inner False False', 'completion']


@pytest.mark.parametrize('how', ['invoke', 'reinvoke', 'reinvoke with hooks'])
async def test_command_that_runs_another_one(how):
    """ctx.invoke and ctx.reinvoke let the cancellation through, but the use of the outer command returned."""
    bot = await make_bot()
    bot.hold = {'root', 'outer'}  # ctx.invoke leaves ctx.command as it is

    @bot.command()
    @commands.max_concurrency(1)
    async def outer(ctx):
        inner = await bot.context(ONE, '!root leaf')
        try:
            if how == 'invoke':
                await ctx.invoke(bot.get_command('root'))
            else:
                await inner.reinvoke(call_hooks='hooks' in how)
        finally:
            bot.log.append('back')

    task = asyncio.create_task(bot.use(ONE, '!outer'))
    await settle()
    task.cancel()
    await asyncio.wait([task])
    await settle()
    assert task.cancelled() and bot.errors == []
    hook = ['after root True False'] if 'hooks' in how else []
    assert bot.log == ['root', *hook, 'back', 'after outer True False']


@text_and_slash
@pytest.mark.parametrize('at', ['callback', 'error handler'])
async def test_text_and_slash_do_the_same(kind, at, caplog):
    bot = HybridBot()
    log = []

    @bot.hybrid_command()
    async def work(ctx):
        await defer(ctx)
        log.append(asyncio.current_task())
        if at == 'error handler':
            raise ValueError
        await asyncio.Event().wait()

    @work.error
    async def on_error(ctx, error):
        await asyncio.Event().wait()

    @work.after_invoke
    async def after(ctx):
        log.append(ctx.command_failed)

    @bot.listen()
    async def on_command_completion(ctx):
        if ctx.command is work:
            log.append('completion')

    @bot.event
    async def on_command_error(ctx, error): ...

    async with discord_with(bot) as (discord,):
        discord.invoke(kind, 'work', 1)
        await discord.settled()
        task = log.pop(0)
        task.cancel()
        await asyncio.wait([task])
        await discord.settled()
        # An event of the client ends quietly
        assert task.cancelled() == (kind == 'slash')
    assert log == [True]
