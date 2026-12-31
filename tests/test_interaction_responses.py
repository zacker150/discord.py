"""Answering an interaction: respond once, then follow up.

A real Bot is logged in to a Discord in memory (tests/fakes), and time is virtual. The tests call the methods of an
interaction from tasks of their own. "Guard" marks behavior that the fixes must keep.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import gc
import logging
import time

import discord
from discord.ext import commands
from discord.webhook.async_ import AsyncWebhookAdapter, async_context
import pytest

from fakes import clock, payloads
from fakes.http import Bucket, Fault, Limits, Rest, memory
from fakes.interactions import Interactions

APP, GUILD, CHANNEL, USER = 20, 33, 22, 44
JSON = {'Content-Type': 'application/json'}
CALLBACK = ('POST', '/interactions/.*/callback')
FOLLOWUP = ('POST', f'/webhooks/{APP}/.*')


def fake_clock(test):
    """Virtual time, also for the library's dates: an interaction expires 15 minutes after the date in its ID."""

    @functools.wraps(test)
    def wrapper(*args, **kwargs):
        clock.run(test(*args, **kwargs), patch_datetime=True)

    return wrapper


@contextlib.contextmanager
def no_errors_logged():
    """The loop of fake_clock reports the errors of tasks. Those that the library catches only get into the log."""
    records = []
    handler = logging.Handler(logging.ERROR)
    handler.emit = records.append
    logging.getLogger().addHandler(handler)
    try:
        yield
    finally:
        logging.getLogger().removeHandler(handler)
    assert records == [], [(record.getMessage(), record.exc_info) for record in records]


class World:
    """Discord, and a bot that is logged in to it. Interactions are handed over here instead of by the gateway.

    `faults` are for the first requests about interactions, `refused` are the codes of all errors that Discord answers with.
    """

    def __init__(self, *faults, refused=(), limits=None, late_code=40060):
        self.faults, self.refused = faults, refused
        self.api = Interactions(APP, activities=True, legacy_modal=True, late_code=late_code)
        self.rest = Rest(bots={'bot': str(APP)}, limits=limits, delay=0.1)
        self.rest.mount(self.api, CALLBACK)
        self.rest.mount(self.api, ('*', f'/webhooks/{APP}/.*'), interaction=True)
        self.rest.mount(self.api, ('*', '/channels/.*'), auth=True)
        self.bot = commands.Bot('!', intents=discord.Intents.none(), max_ratelimit_timeout=30)

    async def __aenter__(self):
        async_context.set(AsyncWebhookAdapter())  # no rate limits left from an earlier test, whose clock was another one
        self._cleanup = contextlib.ExitStack()
        self._cleanup.enter_context(no_errors_logged())
        self._cleanup.enter_context(memory(self.rest))
        try:
            await self.bot.login('bot')
        except BaseException:
            self._cleanup.close()
            raise
        self.rest.plans.extend(self.faults)
        self.rest.expect(*(404 if code in (10015, 10062) else 400 for code in self.refused))
        return self

    async def __aexit__(self, *exc):
        await self.bot.close()
        if not self._cleanup.__exit__(*exc) and exc[0] is None:
            self.api.assert_clean(*self.refused)

    def interaction(self, kind='command', name='go'):
        """A new one. `kind` is command, menu (a user menu), autocomplete or component (a button on a message)."""
        where = dict(user_id=USER, guild_id=GUILD, channel_id=CHANNEL)
        if kind == 'component':
            button = dict(type=2, style=1, label=name, custom_id=name)
            panel = dict(content='panel', components=[dict(type=1, components=[button])])
            message = self.api.store.write(panel, time.time(), str(CHANNEL), author=self.api.user)
            return self.receive(self.api.click(time.time, message['id'], name, **where))
        data = dict(id='5', name=name, type=1)
        if kind == 'menu':
            member = payloads.member(USER, permissions='0')
            user = member.pop('user')
            del member['deaf'], member['mute']
            data.update(type=2, target_id=user['id'])
            data['resolved'] = dict(users={user['id']: user}, members={user['id']: member})
        if kind == 'autocomplete':
            data['options'] = [dict(name='option', type=3, value='', focused=True)]
        return self.receive(self.api.deliver(time.time, kind=4 if kind == 'autocomplete' else 2, data=data, **where))

    def receive(self, event):
        return discord.Interaction(data=event, state=self.bot._connection)

    def again(self, interaction):
        """The same event, delivered a second time: a new object with the same id."""
        return self.receive(self.api.replay(interaction.token))

    async def context(self):
        @self.bot.hybrid_command()
        async def go(ctx):
            pass

        return await self.bot.get_context(self.interaction())

    def shown(self):
        """The messages in the channel. A deferred response is not one yet."""
        found = [message for message in self.api.messages.values() if not message['flags'] & 128]
        return ['(private) ' * bool(message['flags'] & 64) + message['content'] for message in found]

    def requests(self):
        """What Discord got to see, and the status of its answer, even if that got lost."""
        found = []
        for method, path, _, _, _, status in self.api.requests:
            if not path.startswith('/channels'):
                name = 'callback' if path.endswith('/callback') else 'followup' if method == 'POST' else method.lower()
                found.append((name, status))
        return found


async def outcome(coro):
    """What the caller of `coro` sees: 'returned' or the exception."""
    try:
        await coro
    except Exception as e:
        return e
    return 'returned'


async def dispatch(bot, interaction, raises=()):
    """Runs the command as the gateway would, and returns the errors that end its tasks. `raises` are their types."""
    errors = []
    before = asyncio.all_tasks()
    bot.tree._from_interaction(interaction)
    while tasks := asyncio.all_tasks() - before:
        errors += [r for r in await asyncio.gather(*tasks, return_exceptions=True) if isinstance(r, BaseException)]
    assert [type(error) for error in errors] == list(raises), errors
    return errors


# ---- commands that fail ----


async def fail(interaction):
    raise ValueError


async def fail_menu(interaction, user: discord.User):
    raise ValueError


class Failing:
    """A command that fails, and a record of the errors that its handlers get."""

    def __init__(self, world, kind, handler, tree_handler=None):
        self.world, self.bot = world, world.bot
        self.heard, self.tree_heard = [], []
        self.kind = kind
        if kind == 'menu':
            command = self.bot.tree.context_menu(name='go')(fail_menu)
        else:
            command = self.bot.tree.command(name='go', description='go')(fail)

        @command.error
        async def on_error(interaction, error):
            self.heard.append(error)
            await handler(error)

        @self.bot.tree.error
        async def on_tree_error(interaction, error):
            self.tree_heard.append(error)
            if tree_handler is not None:
                await tree_handler(error)

    async def run(self, raises=()):
        self.interaction = self.world.interaction(self.kind)
        return await dispatch(self.bot, self.interaction, raises)


async def ignore(error):
    pass


async def break_down(error):
    raise RuntimeError('could not answer')


class Hybrid:
    """The same for a hybrid command, which reports to on_command_error."""

    def __init__(self, world, handler):
        self.bot = world.bot
        self.heard = []

        @self.bot.hybrid_command()
        async def go(ctx):
            raise ValueError

        @go.error
        async def go_error(ctx, error):
            await handler(error)

        @self.bot.event
        async def on_command_error(ctx, error):
            self.heard.append(type(error))


# ---- Interaction.command_failed (FailedFlag) ----


@fake_clock
async def test_command_failed_is_set_for_context_menus():
    async with World() as w:
        failing = Failing(w, 'menu', ignore)
        await failing.run()
        assert failing.interaction.command_failed


@pytest.mark.parametrize('handler', [ignore, break_down])
@fake_clock
async def test_command_failed_is_set_for_hybrid_commands(handler):
    async with World() as w:
        hybrid = Hybrid(w, handler)
        interaction = w.interaction()
        await dispatch(hybrid.bot, interaction, raises=[commands.CommandInvokeError] * (handler is break_down))
        assert interaction.command_failed


@fake_clock
async def test_command_failed_is_not_set_for_a_command_that_works():
    """Guard."""
    async with World() as w:

        @w.bot.tree.context_menu(name='menu')
        async def menu(interaction, user: discord.User):
            pass

        @w.bot.hybrid_command()
        async def go(ctx):
            pass

        for name, kind in (('menu', 'menu'), ('go', 'command')):
            interaction = w.interaction(kind, name)
            await dispatch(w.bot, interaction)
            assert not interaction.command_failed


# ---- delete_after (DeleteNoise) ----


async def send_and_delete(w):
    await w.interaction().response.send_message('bye', delete_after=5)


async def edit_and_delete(w):
    await w.interaction('component').response.edit_message(content='bye', delete_after=5)


async def context_send_and_delete(w):  # InteractionMessage.delete
    await (await w.context()).send('bye', delete_after=5)


async def follow_up_and_delete(w):  # WebhookMessage.delete
    ctx = await w.context()
    await ctx.defer()
    await ctx.send('bye', delete_after=5)


@pytest.mark.parametrize('fault', ['drop', 'json'])
@pytest.mark.parametrize('call', [send_and_delete, edit_and_delete, context_send_and_delete, follow_up_and_delete])
@fake_clock
async def test_failed_deletion_is_ignored(call, fault):
    async with World() as w:
        await call(w)
        assert w.shown() == ['bye']
        w.rest.plans.append(Fault(fault, after=True))
        await asyncio.sleep(10)
        assert w.requests()[-1] == ('delete', 204)


@fake_clock
async def test_failed_deletion_of_a_channel_message_is_ignored():
    async with World() as w:
        await w.bot.get_partial_messageable(CHANNEL).send('bye', delete_after=5)
        # Longer than the bot's max_ratelimit_timeout, so the library raises RateLimited
        limited = {'code': 0, 'message': 'Slow down.', 'retry_after': 120, 'global': False}
        w.rest.plans.append(Fault((429, {**JSON, 'Via': '1.1 google'}, limited)))
        await asyncio.sleep(10)
        assert [request.status for request in w.rest.requests if request.method == 'DELETE'] == [429]
        assert w.shown() == ['bye']


@fake_clock
async def test_deletion_survives_garbage_collection():
    """Guard. The library keeps no reference to the task, but the event loop does."""
    async with World() as w:
        await send_and_delete(w)
        for _ in range(20):
            gc.collect()
            await asyncio.sleep(0.5)
        assert w.shown() == []


# ---- the webhook rate limit. The fixes above need that a reply is handed over at once ----


@pytest.mark.parametrize('timeout', [0.05, 0.5])  # before and after the reply, which says to wait 5 seconds
@fake_clock
async def test_cancelled_followup_does_not_block_the_deletion(timeout):
    """Guard."""
    limits = Limits()
    limits.bind(Bucket('followup', 1, 5, fixed=True), FOLLOWUP)
    async with World(limits=limits) as w:
        ctx = await w.context()
        await ctx.interaction.response.send_message('hi', delete_after=1)
        await outcome(asyncio.wait_for(ctx.send('more'), timeout))
        await asyncio.sleep(60)
        assert ('delete', 204) in w.requests()
