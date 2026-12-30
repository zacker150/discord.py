"""Answering an interaction: respond once, then follow up.

Only the network and the clock are fake, see fake_interactions.py. "Guard" marks behavior that the fixes must keep.
"""

from __future__ import annotations

import asyncio
import gc

import discord
import pytest

from fake_interactions import (
    FakeSession,
    fake_clock,
    make_context,
    make_interaction,
    outcome,
)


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
