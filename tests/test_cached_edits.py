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
async def test_update_counts_even_if_it_repeats_what_a_reply_said():
    """Two pins, and then somebody else unpins it. The reply to the first pin comes last."""
    w = World(steps=True)
    first, one = await w.start(w.message.pin())
    second, two = await w.start(w.message.pin())
    await one.handle()
    await two.handle()  # Nothing changes
    await two.reply()
    await second
    w.discord.deliver()  # The update of the first pin
    w.discord.change('message', pinned=False)
    w.discord.deliver()
    await one.reply()
    await first
    assert w.message.pinned is False


@pytest.mark.asyncio
@pytest.mark.parametrize('pin', [True, False])
async def test_last_reply_wins_without_updates(pin):
    """Two calls at once on a message that isn't cached. The second one asks for what the message shows already."""
    w = World(steps=True, message={'pinned': not pin})
    message = copy.copy(w.message)  # Like one that was fetched
    calls = [message.pin, message.unpin] if pin else [message.unpin, message.pin]
    first, one = await w.start(calls[0]())
    second, two = await w.start(calls[1]())
    for request in (one, two):
        await request.handle()
    for request in (one, two):
        await request.reply()
    await first
    await second
    assert message.pinned is w.discord.message['pinned'] is not pin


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


@pytest.mark.asyncio
async def test_fetched_message_keeps_newer_state_of_its_thread():
    w = World(steps=True)
    w.discord.message['thread'] = dict(w.discord.post, name='old', applied_tags=['1'])
    task, request = await w.start(w.message.fetch())
    await request.handle()  # Discord reads the message, with the thread as it is now
    w.discord.change('post', name='new', applied_tags=['1', '2'])
    w.discord.deliver()
    await request.reply()
    message = await task
    assert message.thread is w.post
    assert w.post.name == 'new'
    assert [tag.id for tag in w.post.applied_tags] == [1, 2]


@pytest.mark.asyncio
async def test_fetched_message_has_a_thread_that_is_not_cached():
    w = World()
    w.discord.message['thread'] = dict(w.discord.post, id='71', name='other')
    message = await w.message.fetch()
    assert message.thread is not None and message.thread.name == 'other'
    assert w.guild.get_thread(71) is None
