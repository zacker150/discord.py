"""Answering an interaction: respond once, then follow up.

Only the network and the clock are fake, see fake_interactions.py. "Guard" marks behavior that the fixes must keep.
"""

from __future__ import annotations

import asyncio
import gc

import discord
from discord.ext import commands
import pytest

from fake_interactions import (
    FakeSession,
    dispatch,
    fake_clock,
    make_bot,
    make_context,
    make_interaction,
    outcome,
)


# ---- commands that fail ----


async def fail(interaction):
    raise ValueError


async def fail_menu(interaction, user: discord.User):
    raise ValueError


class Failing:
    """A bot with a command that fails, and a record of the errors that its handlers get."""

    def __init__(self, kind, handler, tree_handler=None):
        self.bot = make_bot(FakeSession())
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
        self.interaction = make_interaction(self.bot, kind=self.kind)
        return await dispatch(self.bot, self.interaction, raises)


async def ignore(error):
    pass


async def break_down(error):
    raise RuntimeError('could not answer')


class Hybrid:
    """The same for a hybrid command, which reports to on_command_error."""

    def __init__(self, handler):
        self.session = FakeSession()
        self.bot = make_bot(self.session)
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

        self.command = go


# ---- Interaction.command_failed (FailedFlag) ----


@fake_clock
async def test_command_failed_is_set_for_context_menus():
    failing = Failing('menu', ignore)
    await failing.run()
    assert failing.interaction.command_failed


@pytest.mark.parametrize('handler', [ignore, break_down])
@fake_clock
async def test_command_failed_is_set_for_hybrid_commands(handler):
    hybrid = Hybrid(handler)
    interaction = make_interaction(hybrid.bot)
    await dispatch(hybrid.bot, interaction, raises=[commands.CommandInvokeError] * (handler is break_down))
    assert interaction.command_failed


@fake_clock
async def test_command_failed_is_not_set_for_a_command_that_works():
    """Guard."""
    bot = make_bot(FakeSession())

    @bot.tree.context_menu(name='menu')
    async def menu(interaction, user: discord.User):
        pass

    @bot.hybrid_command()
    async def go(ctx):
        pass

    for name, kind in (('menu', 'menu'), ('go', 'command')):
        interaction = make_interaction(bot, name, kind)
        await dispatch(bot, interaction)
        assert not interaction.command_failed


# ---- delete_after (DeleteNoise) ----


async def send_and_delete(ctx):
    await ctx.interaction.response.send_message('bye', delete_after=5)


async def edit_and_delete(ctx):
    interaction = make_interaction(ctx.bot, kind='component')
    await interaction.response.edit_message(content='bye', delete_after=5)


async def context_send_and_delete(ctx):  # InteractionMessage.delete
    await ctx.send('bye', delete_after=5)


async def follow_up_and_delete(ctx):  # WebhookMessage.delete
    await ctx.interaction.response.defer()
    await ctx.send('bye', delete_after=5)


@pytest.mark.parametrize('fault', ['lost_disconnect', 'not_json'])
@pytest.mark.parametrize('call', [send_and_delete, edit_and_delete, context_send_and_delete, follow_up_and_delete])
@fake_clock
async def test_failed_deletion_is_ignored(call, fault):
    session = FakeSession()
    await call(await make_context(session))
    session.faults = [fault]
    await asyncio.sleep(10)
    assert session.log[-1][0] == 'delete'


@fake_clock
async def test_failed_deletion_of_a_channel_message_is_ignored():
    calls = []

    async def delete_message(*args, **kwargs):
        calls.append(args)
        raise discord.RateLimited(120)  # with Client(max_ratelimit_timeout=...)

    ctx = await make_context(FakeSession())
    ctx.bot.http.delete_message = delete_message
    await discord.PartialMessage(channel=ctx.channel, id=77).delete(delay=5)
    await asyncio.sleep(10)
    assert len(calls) == 1


@fake_clock
async def test_deletion_survives_garbage_collection():
    """Guard. The library keeps no reference to the task, but the event loop does."""
    session = FakeSession()
    await send_and_delete(await make_context(session))
    for _ in range(20):
        gc.collect()
        await asyncio.sleep(0.5)
    assert session.visible == []


# ---- the webhook rate limit. The fixes above need that a reply is handed over at once ----


@fake_clock
async def test_cancelled_followup_does_not_block_the_deletion():
    """Guard."""
    session = FakeSession(['ok', 'limited'])
    ctx = await make_context(session)
    await ctx.interaction.response.send_message('hi', delete_after=0.3)
    await outcome(asyncio.wait_for(ctx.send('more'), 0.05))
    await asyncio.sleep(60)
    assert ('delete', 204) in session.log
