"""The library's copies of what the bot edits, while replies and events come in different orders. See specs/cached-edits."""

from __future__ import annotations

import asyncio
import copy

import discord
import pytest

from cached_edits_world import World
from fakes.clock import settle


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


def tags(*ids):
    return [discord.Object(id) for id in ids]


@pytest.mark.asyncio
async def test_tags_of_a_post_add_up_before_the_events_arrive():
    w = World()
    await w.post.add_tags(*tags(1, 2))
    await w.post.add_tags(*tags(2, 3))
    await w.post.remove_tags(*tags(1, 6))
    assert w.discord.post['applied_tags'] == ['2', '3']
    w.discord.deliver()
    assert [tag.id for tag in w.post.applied_tags] == [2, 3]


@pytest.mark.asyncio
async def test_add_does_not_bring_back_a_tag_that_somebody_else_removed():
    w = World(post={'applied_tags': ['4', '5']})
    w.discord.change('post', applied_tags=['5'])  # The update hasn't arrived
    await w.post.add_tags(*tags(1))
    assert w.discord.post['applied_tags'] == ['5', '1']


@pytest.mark.asyncio
async def test_tags_keep_what_somebody_else_has_done():
    w = World()
    w.discord.change('post', applied_tags=['4', '5'])
    await w.post.add_tags(*tags(1))
    w.discord.change('post', applied_tags=['5', '1'])
    await w.post.remove_tags(*tags(5))
    assert w.discord.post['applied_tags'] == ['1']


async def finish(w):
    """Handles and answers all requests, one after another."""
    done = 0
    while done < len(w.discord.requests):
        for request in w.discord.requests[done:]:
            await request.handle()
            await request.reply()
            done += 1
        await settle()


@pytest.mark.asyncio
async def test_edits_of_the_same_tags_take_turns():
    w = World(steps=True, post={'applied_tags': ['6']})
    calls = [w.post.add_tags(*tags(1)), w.post.add_tags(*tags(2)), w.post.remove_tags(*tags(6))]
    calls = [asyncio.ensure_future(call) for call in calls]
    await settle()
    assert [request.name for request in w.discord.requests] == ['get channel']
    await finish(w)
    await asyncio.gather(*calls)
    assert w.discord.post['applied_tags'] == ['1', '2']


@pytest.mark.asyncio
async def test_edits_of_different_things_do_not_wait_for_each_other():
    w = World(steps=True)
    add, request = await w.start(w.post.add_tags(*tags(1)))
    create, other = await w.start(w.forum.create_tag(name='new'))
    assert other is not request
    for call in (add, create):
        call.cancel()
    await asyncio.gather(add, create, return_exceptions=True)


def test_call_that_hangs_in_a_closed_loop_does_not_block_the_next_loop():
    async def hang():
        w = World(steps=True)
        task, _ = await w.start(w.post.add_tags(*tags(1)))
        return task

    async def again():
        w = World()
        await asyncio.wait_for(w.post.add_tags(*tags(2)), 10)
        assert w.discord.post['applied_tags'] == ['2']

    first, second = asyncio.new_event_loop(), asyncio.new_event_loop()
    task = first.run_until_complete(hang())
    try:
        second.run_until_complete(again())
    finally:
        second.close()
        task.cancel()
        first.run_until_complete(asyncio.gather(task, return_exceptions=True))
        first.close()


@pytest.mark.asyncio
async def test_replaced_tags_are_not_undone_by_an_add_at_the_same_time():
    w = World(steps=True, post={'applied_tags': ['6']})
    add, request = await w.start(w.post.add_tags(*tags(1)))
    replace = asyncio.ensure_future(w.post.edit(applied_tags=tags(2)))
    rename, other = await w.start(w.post.edit(name='new'))
    assert other is not request  # An edit without tags doesn't wait
    await finish(w)
    await asyncio.gather(add, replace, rename)
    assert w.discord.post['applied_tags'] == ['2']
    assert w.discord.post['name'] == 'new'


@pytest.mark.asyncio
@pytest.mark.parametrize('at', ['read', 'edit'])
@pytest.mark.parametrize('cancel', [True, False])
async def test_next_edit_of_tags_runs_after_a_failed_one(at, cancel):
    w = World(steps=True)
    first, request = await w.start(w.post.add_tags(*tags(1)))
    if at == 'edit':
        await request.handle()
        await request.reply()
        request = w.discord.requests[-1]
    second = asyncio.ensure_future(w.post.add_tags(*tags(2)))
    if cancel:
        first.cancel()
        await settle()
    else:
        await request.refuse()
    w.discord.requests = w.discord.requests[-1:]
    await finish(w)
    await second
    assert w.discord.post['applied_tags'] == ['2']
    with pytest.raises(asyncio.CancelledError if cancel else discord.HTTPException):
        await first


@pytest.mark.asyncio
async def test_new_tags_of_a_forum_add_up_before_the_events_arrive():
    w = World()
    w.discord.forum['available_tags'][0].update(moderated=True, emoji_name='\N{FIRE}')
    w.discord.forum['available_tags'][1].update(emoji_id='77')
    before = copy.deepcopy(w.discord.forum['available_tags'])
    first = await w.forum.create_tag(name='first')
    second = await w.forum.create_tag(name='second')
    after = w.discord.forum['available_tags']
    assert after[:6] == before
    assert [(tag['name'], tag['id']) for tag in after[6:]] == [('first', str(first.id)), ('second', str(second.id))]


@pytest.mark.asyncio
async def test_edits_of_the_tags_of_a_forum_take_turns():
    w = World(steps=True)
    calls = [w.forum.create_tag(name='first'), w.forum.create_tag(name='second')]
    calls += [w.forum.edit(available_tags=[discord.ForumTag(name='only')]), w.forum.create_tag(name='last')]
    calls = [asyncio.ensure_future(call) for call in calls]
    await settle()
    assert [request.name for request in w.discord.requests] == ['get channel']
    await finish(w)
    made = await asyncio.gather(*calls)
    after = w.discord.forum['available_tags']
    assert [tag['name'] for tag in after] == ['only', 'last']
    assert str(made[-1].id) == after[-1]['id']


@pytest.mark.asyncio
async def test_turns_leave_nothing_behind():
    w = World()
    await asyncio.gather(*(w.post.add_tags(*tags(i)) for i in range(1, 5)))
    assert len(w.discord.post['applied_tags']) == 4
    assert not discord.utils._edit_locks
