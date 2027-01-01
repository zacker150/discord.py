"""Waiting for events, and who else gets them: Client.wait_for, Client.dispatch and the listeners of a Bot.

specs/event-waiters has a model of this. The section titles below are the names of the bugs in its README.
"""

from __future__ import annotations

import asyncio
import functools
import inspect

import discord
import pytest
from discord.ext import commands

from fake_views import CHANNEL, on_fake_clock
from fakes import clock
from fakes.clock import settle


class Bot(commands.Bot):
    def __init__(self):
        super().__init__('!', intents=discord.Intents.none())
        self.handled = []

    async def on_ping(self, number):
        self.handled.append(number)

    def wait(self, check=None, **options):
        """A task that waits for a ping."""
        return asyncio.create_task(self.wait_for('ping', check=check, **options))


def with_bot(function):
    """Runs an async test on virtual time, with a Bot that isn't connected as its argument `bot`."""

    async def main(**kwargs):
        bot = Bot()
        async with bot:
            await asyncio.wait_for(function(bot, **kwargs), 1000)

    @functools.wraps(function)
    def test(**kwargs):
        clock.run(main(**kwargs))

    # pytest must not take `bot` for a fixture
    signature = inspect.signature(function)
    test.__signature__ = signature.replace(parameters=[p for n, p in signature.parameters.items() if n != 'bot'])
    return test


async def ends(task):
    """How a wait that should be over has ended."""
    await settle()
    assert task.done(), 'still waiting'
    return 'cancelled' if task.cancelled() else task.exception() or task.result()


# OwnCancel: a check ends its own wait and then answers. Setting the result raised an error out of dispatch()


@pytest.mark.parametrize('answer', ['yes', 'no', 'error', 'cancelled'])
@with_bot
async def test_check_that_cancels_its_own_wait(bot, answer, caplog):
    def check(number):
        own.cancel()
        if answer == 'error':
            raise ValueError
        if answer == 'cancelled':
            raise asyncio.CancelledError
        return answer == 'yes'

    first, own, last = bot.wait(), bot.wait(check), bot.wait()
    await settle()
    bot.dispatch('ping', 1)
    assert [await ends(task) for task in (first, own, last)] == [1, 'cancelled', 1]
    # Nobody else would see the error
    logged = [type(record.exc_info[1]) for record in caplog.records if record.exc_info]
    assert logged == ([ValueError] if answer == 'error' else [])

    # The first wait has its result. Another event must not touch it
    bot.dispatch('ping', 2)
    await settle()
    assert bot.handled == [1, 2]


# BadAnswer, CancelledAnswer: a check fails in a way that dispatch() passed on to its caller


class Array:
    """Like one of numpy."""

    def __bool__(self):
        raise ValueError('ambiguous')


def raise_cancelled(number):
    raise asyncio.CancelledError


@pytest.mark.parametrize(
    'check, outcome',
    [
        (lambda number: 1 / 0, ZeroDivisionError),
        (lambda number: Array(), ValueError),
        (lambda number: next(iter(())), RuntimeError),  # StopIteration. Before Python 3.13 a future refuses it
        (raise_cancelled, 'cancelled'),
    ],
    ids=['error', 'bool', 'StopIteration', 'CancelledError'],
)
@with_bot
async def test_check_that_fails(bot, check, outcome):
    first, failing, last = bot.wait(), bot.wait(check), bot.wait()
    await settle()
    bot.dispatch('ping', 1)
    bot.dispatch('ping', 2)
    end = await ends(failing)
    assert end == outcome or isinstance(outcome, type) and type(end) is outcome
    assert [await ends(first), await ends(last)] == [1, 1]
    assert bot.handled == [1, 2]


@pytest.mark.parametrize('error', [KeyboardInterrupt, SystemExit])
@with_bot
async def test_check_that_ends_the_program(bot, error):
    def check(number):
        raise error

    bot.wait(check)
    await settle()
    with pytest.raises(error):
        bot.dispatch('ping', 1)


@on_fake_clock
async def test_bot_stays_connected(d):
    """The same with a message from Discord. The error ended Client.start(), and with it the bot."""
    handled = []

    @d.client.event
    async def on_message(message):
        handled.append(message.content)

    def check(message):
        own.cancel()
        return True

    own = asyncio.create_task(d.client.wait_for('message', check=check))
    other = asyncio.create_task(d.client.wait_for('message'))
    await settle()
    for content in ('one', 'two'):
        d.api.store.write({'content': content}, 0, str(CHANNEL), author=d.api.user)
        await d.seen()
    assert (await other).content == 'one'
    assert handled == ['one', 'two']
    assert not d.client.is_closed()


@with_bot
async def test_check_that_ends_other_waits(bot):
    def check(number):
        before.cancel()
        after.cancel()
        return True

    asked = []
    before, own, after = bot.wait(lambda number: False), bot.wait(check), bot.wait(asked.append)
    last = bot.wait()
    await settle()
    bot.dispatch('ping', 1)
    assert [await ends(task) for task in (before, own, after, last)] == ['cancelled', 1, 'cancelled', 1]
    assert asked == []


@pytest.mark.parametrize('args, result', [((), None), ((0,), 0), (((),), ()), ((None,), None), ((1, 2), (1, 2))])
@with_bot
async def test_result(bot, args, result):
    waiting = asyncio.create_task(bot.wait_for('pong'))
    await settle()
    bot.dispatch('pong', *args)
    assert await waiting == result


# NestedEvent: a check dispatches the event that it is checking. Waiters were removed by indexes that were out of date


@with_bot
async def test_event_inside_of_a_check(bot):
    def check(number):
        if number == 1:
            bot.dispatch('ping', 2)
        return number == 4

    second, first = bot.wait(lambda number: number == 2), bot.wait(lambda number: number == 1)
    nesting, also_first = bot.wait(check), bot.wait(lambda number: number == 1)
    await settle()
    bot.dispatch('ping', 1)
    assert [await ends(task) for task in (second, first, also_first)] == [2, 1, 1]
    bot.dispatch('ping', 3)
    bot.dispatch('ping', 4)
    assert await ends(nesting) == 4
    assert bot.handled == [2, 1, 3, 4]


@with_bot
async def test_every_wait_ends_inside_of_a_check(bot):
    def check(number):
        if number == 1:
            bot.dispatch('ping', 2)
            late.append(bot.wait())
        return True

    late = []
    nesting, other = bot.wait(check), bot.wait()
    await settle()
    bot.dispatch('ping', 1)
    assert [await ends(nesting), await ends(other)] == [2, 2]
    bot.dispatch('ping', 3)
    assert await ends(late[0]) == 3
    assert bot.handled == [2, 1, 3]


# JoinsEvent: a check calls wait_for(). The new wait got the event from before it


@with_bot
async def test_wait_that_starts_inside_of_a_check(bot):
    def check(number):
        if not late:
            late.append(bot.wait())
        return False

    late = []
    waiting = bot.wait(check)
    await settle()
    bot.dispatch('ping', 1)
    await settle()
    bot.dispatch('ping', 2)
    assert await ends(late[0]) == 2
    assert not waiting.done()
