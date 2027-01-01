"""The library's copies of what the bot edits, while replies and events come in different orders. See specs/cached-edits."""

from __future__ import annotations

import copy

import pytest

from cached_edits_world import World


@pytest.mark.asyncio
@pytest.mark.parametrize('pin', [True, False])
async def test_late_pin_reply_keeps_newer_update(pin):
    w = World(steps=True, message={'pinned': not pin})
    task, request = await w.start(w.message.pin() if pin else w.message.unpin())
    await request.handle()
    w.discord.change('message', pinned=not pin)  # Somebody else undoes it
    w.discord.deliver()
    await request.reply()
    await task
    assert w.message.pinned is not pin


@pytest.mark.asyncio
@pytest.mark.parametrize('pin', [True, False])
async def test_pin_shows_in_message_after_call(pin):
    """Also if an update from before the pin arrives in between. It has the old value."""
    w = World(steps=True, message={'pinned': not pin})
    task, request = await w.start(w.message.pin() if pin else w.message.unpin())
    w.discord.change('message', content='new')
    await request.handle()
    w.discord.deliver(1)
    await request.reply()
    await task
    assert w.message.content == 'new'
    assert w.message.pinned is pin
    w.discord.deliver()
    assert w.message.pinned is pin


@pytest.mark.asyncio
async def test_unpin_shows_if_the_update_of_the_pin_before_is_late():
    w = World(steps=True)
    task, request = await w.start(w.message.pin())
    await request.handle()
    await request.reply()
    await task
    task, request = await w.start(w.message.unpin())
    w.discord.deliver()  # The update of the pin
    await request.handle()
    await request.reply()
    await task
    assert w.message.pinned is False


@pytest.mark.asyncio
async def test_reply_of_earlier_call_does_not_undo_later_call():
    """The unpin changes nothing, but its reply comes last. The update of the pin repeats what the reply to it said."""
    w = World(steps=True)
    unpin, first = await w.start(w.message.unpin())
    await first.handle()
    pin, second = await w.start(w.message.pin())
    await second.handle()
    await second.reply()
    await pin
    w.discord.deliver()
    await first.reply()
    await unpin
    assert w.message.pinned is True


@pytest.mark.asyncio
async def test_pin_of_pinned_message_keeps_newer_unpin():
    """The value was known before the call, so the update of somebody else is the newest."""
    w = World(steps=True, message={'pinned': True})
    task, request = await w.start(w.message.pin())
    await request.handle()  # Nothing changes, and there is no update
    w.discord.change('message', pinned=False)
    w.discord.deliver()
    await request.reply()
    await task
    assert w.message.pinned is False


@pytest.mark.asyncio
async def test_pin_shows_in_copy_of_a_message():
    """`before` in on_message_edit is a copy. It gets no updates, so the reply is the only news."""
    w = World(steps=True)
    older = copy.copy(w.message)
    task, request = await w.start(older.pin())
    await request.handle()
    w.discord.change('message', pinned=False)
    w.discord.deliver()
    await request.reply()
    await task
    assert older.pinned is True
    assert w.message.pinned is False


@pytest.mark.asyncio
async def test_pin_of_messages_without_updates():
    """Only the cached message gets updates."""
    w = World()
    fetched = await w.message.fetch()
    await fetched.pin()
    assert fetched.pinned
    await fetched.unpin()
    assert not fetched.pinned
    partial = w.guild.get_channel(20).get_partial_message(100)
    await partial.pin()
    await partial.unpin()
