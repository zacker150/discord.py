"""The library's copies of what the bot edits, while replies and events come in different orders. See specs/cached-edits."""

from __future__ import annotations

import asyncio
import copy

import discord
import pytest

from cached_edits_world import World, poll, scheduled_event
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


@pytest.mark.asyncio
async def test_features_of_a_guild_add_up_before_the_events_arrive():
    w = World(guild={'features': ['NEWS', 'RAID_ALERTS_DISABLED']})
    await w.guild.edit(invites_disabled=True)
    await w.guild.edit(raid_alerts_disabled=False)
    w.discord.change('guild', features=w.discord.guild['features'] + ['COMMUNITY'])  # By somebody else
    edited = await w.guild.edit(discoverable=True)
    after = ['COMMUNITY', 'DISCOVERABLE', 'INVITES_DISABLED', 'NEWS']
    assert sorted(w.discord.guild['features']) == sorted(edited.features) == after
    w.discord.deliver()
    assert sorted(w.guild.features) == after
    await w.guild.edit(community=False, discoverable=False, invites_disabled=False, raid_alerts_disabled=True)
    assert sorted(w.discord.guild['features']) == ['NEWS', 'RAID_ALERTS_DISABLED']


@pytest.mark.asyncio
async def test_edits_of_the_features_of_a_guild_take_turns():
    w = World(steps=True)
    calls = [w.guild.edit(invites_disabled=True), w.guild.edit(raid_alerts_disabled=True), w.guild.edit(name='new')]
    calls = [asyncio.ensure_future(call) for call in calls]
    await settle()
    # An edit without features neither waits nor reads
    assert [request.name for request in w.discord.requests] == ['get guild', 'edit guild']
    await finish(w)
    await asyncio.gather(*calls)
    assert sorted(w.discord.guild['features']) == ['INVITES_DISABLED', 'RAID_ALERTS_DISABLED']
    assert w.discord.guild['name'] == 'new'


@pytest.mark.asyncio
async def test_edit_of_the_features_of_a_guild_reads_after_the_reply_to_the_one_before():
    """Also if one of the calls is on a fetched object of the same guild."""
    w = World(steps=True)
    fetched = discord.Guild(data=w.discord.sent_guild(), state=w.state)
    first, read = await w.start(w.guild.edit(invites_disabled=True))
    second, _ = await w.start(fetched.edit(raid_alerts_disabled=True))
    await read.handle()
    await read.reply()
    edit = w.discord.requests[-1]
    for step in (edit.handle, edit.reply):
        assert [request.name for request in w.discord.requests] == ['get guild', 'edit guild']
        await step()
    assert [request.name for request in w.discord.requests] == ['get guild', 'edit guild', 'get guild']
    w.discord.requests = w.discord.requests[-1:]
    await finish(w)
    await asyncio.gather(first, second)
    assert sorted(w.discord.guild['features']) == ['INVITES_DISABLED', 'RAID_ALERTS_DISABLED']


@pytest.mark.asyncio
async def test_features_of_a_guild_are_not_edited_if_the_read_fails():
    w = World(steps=True)
    task, read = await w.start(w.guild.edit(invites_disabled=True))
    await read.refuse()
    assert w.discord.requests == [read]
    with pytest.raises(discord.DiscordServerError):
        await task


@pytest.mark.asyncio
async def test_edit_of_a_guild_sends_each_feature_once_and_the_reason():
    w = World(guild={'features': ['INVITES_DISABLED', 'NEWS']})
    await w.guild.edit(invites_disabled=True, reason='raid')
    sent = w.discord.requests[-1].sent
    assert sorted(sent['features']) == ['INVITES_DISABLED', 'NEWS']
    assert sent['reason'] == 'raid'
    await w.guild.edit(name='new', reason='other')
    assert w.discord.requests[-1].sent == dict(name='new', reason='other')


@pytest.mark.asyncio
async def test_guild_becomes_a_community_only_with_its_channels():
    w = World()
    channel = w.guild.get_channel(20)
    with pytest.raises(ValueError):
        await w.guild.edit(community=True, rules_channel=channel)
    assert not w.discord.requests
    await w.guild.edit(community=True, rules_channel=channel, public_updates_channel=channel)
    assert w.discord.guild['features'] == ['COMMUNITY']
    assert w.discord.guild['rules_channel_id'] == w.discord.guild['public_updates_channel_id'] == 20


def votes(poll):
    return [answer.vote_count for answer in poll.answers]


@pytest.mark.asyncio
@pytest.mark.parametrize('result_first', [True, False])
async def test_cached_poll_gets_its_final_result(result_first):
    w = World(message={'poll': poll({1: 1, 2: 3})})
    held = w.message.poll
    answers = held.answers
    steps = [
        lambda: w.discord.change('message', poll=poll({1: 5, 3: 4}, final=True)),  # Nobody voted for 2 in the end
        lambda: w.discord.poll_result(9, 1, 5),
    ]
    for step in reversed(steps) if result_first else steps:
        step()
    w.discord.deliver()
    assert w.message.poll is held and held.answers == answers
    assert held.is_finalized()
    assert votes(held) == [5, 0, 4]
    assert held.total_votes == 9
    assert held.victor_answer is answers[0] and answers[0].victor
    assert all(answer.poll is held for answer in answers)
    assert held.message is w.message


@pytest.mark.asyncio
async def test_message_before_the_edit_has_the_old_poll():
    w = World(message={'poll': poll({1: 1})})
    w.discord.change('message', poll=poll({1: 2}, final=True))
    w.discord.deliver()
    ((before, after),) = [args[1:] for args in w.dispatched if args[0] == 'message_edit']
    (raw,) = [args[1] for args in w.dispatched if args[0] == 'raw_message_edit']
    assert raw.cached_message is before
    assert votes(before.poll) == [1, 0, 0] and not before.poll.is_finalized()
    assert before.poll.message is before and before.poll.answers[0].poll is before.poll
    assert votes(after.poll) == votes(w.message.poll) == [2, 0, 0] and after.poll.is_finalized()


@pytest.mark.asyncio
async def test_finished_poll_does_not_change():
    w = World(message={'poll': poll({1: 2}, final=True)})
    w.discord.vote(1)  # Votes that came before the end, and arrive late
    w.discord.vote(2, added=False)
    w.discord.change('message', poll=dict(poll({1: 1}), expiry='2031-01-01T00:00:00+00:00'))
    without = dict(poll({}), expiry='2031-01-01T00:00:00+00:00')
    del without['results']
    w.discord.change('message', poll=without)
    expiry = w.message.poll.expires_at
    w.discord.deliver()
    assert w.message.poll.is_finalized() and votes(w.message.poll) == [2, 0, 0]
    assert w.message.poll.expires_at == expiry
    assert [args[0] for args in w.dispatched].count('poll_vote_add') == 1


@pytest.mark.asyncio
async def test_update_without_counts_keeps_them():
    w = World(message={'poll': poll({1: 2})})
    without = poll({})
    del without['results']
    w.discord.change('message', poll=without, pinned=True)
    del w.discord.message['poll']
    w.discord.change('message', pinned=False)
    w.discord.deliver()
    assert votes(w.message.poll) == [2, 0, 0]


@pytest.mark.asyncio
async def test_poll_that_an_edit_adds_to_a_cached_message():
    """A deferred reply to an interaction can become a poll."""
    w = World()
    w.discord.change('message', poll=poll({2: 1}))
    w.discord.deliver()
    assert votes(w.message.poll) == [0, 1, 0]
    assert w.message.poll.message is w.message


@pytest.mark.asyncio
async def test_votes_of_users_who_are_not_cached_count():
    w = World(message={'poll': poll({})})
    for user_id in (2, 555, 556):
        w.discord.vote(1, user_id)
    w.discord.vote(1, 556, added=False)
    w.discord.deliver()
    assert votes(w.message.poll) == [2, 0, 0]
    rich = [args[1].id for args in w.dispatched if args[0] in ('poll_vote_add', 'poll_vote_remove')]
    assert rich == [2]


@pytest.mark.asyncio
@pytest.mark.parametrize('result', ['before the reply', 'after the reply', 'in the reply'])
async def test_result_of_a_poll_that_the_bot_ends(result):
    w = World(steps=True, message={'poll': poll({1: 1})})
    held = w.message.poll
    task, request = await w.start(held.end())
    now = '2029-01-01T00:00:00+00:00'  # The poll ends earlier than planned
    w.discord.message['poll'] = dict(poll({1: 4} if result == 'in the reply' else {1: 3}, result == 'in the reply'), expiry=now)
    await request.handle()
    w.discord.change('message', poll=dict(poll({1: 4}, final=True), expiry=now))
    w.discord.poll_result(4, 1, 4)
    if result == 'before the reply':
        w.discord.deliver()
    await request.reply()
    assert await task is held
    assert votes(held) == ([3, 0, 0] if result == 'after the reply' else [4, 0, 0])
    assert held.expires_at == discord.utils.parse_time(now)
    w.discord.deliver()
    assert w.message.poll is held and held.message is w.message
    assert held.is_finalized() and votes(held) == [4, 0, 0]
    assert held.victor_answer is not None and held.victor_answer.victor and held.victor_answer.poll is held


@pytest.mark.asyncio
async def test_number_of_interested_users_follows_the_events():
    w = World(events=[scheduled_event(user_count=3)])
    for user_id in (2, 555, 556):  # Only 2 is cached
        w.discord.interest(user_id)
    w.discord.interest(555, added=False)
    w.discord.deliver()
    assert w.event.user_count == 5
    rich = [(name, event, user.id) for name, event, user in w.dispatched]
    assert rich == [('scheduled_event_user_add', w.event, 2)]
    assert w.event._users == {2: w.client.get_user(2)}
    w.discord.interest(2, added=False)
    w.discord.deliver()
    assert w.event.user_count == 4
    assert not w.event._users


@pytest.mark.asyncio
async def test_edit_of_an_event_keeps_the_number_of_interested_users():
    w = World(events=[scheduled_event(user_count=3)])
    edited = await w.event.edit(name='new')
    started = await w.event.start()
    assert edited.user_count == started.user_count == 3
    w.discord.interest(555)
    w.discord.deliver()
    before, after = w.dispatched[0][1:]
    assert before.user_count == 3 and after is w.event
    assert w.event.user_count == 4
    w.discord.event_fields['user_count'] = 7
    assert (await w.event.edit(name='newer')).user_count == 7
    w.discord.deliver()
    assert w.event.user_count == 7


@pytest.mark.asyncio
@pytest.mark.parametrize('told, count', [({}, 1), ({'user_count': 2}, 3)])
async def test_new_event_starts_with_nobody(told, count):
    """Discord doesn't send the number. If it did, that one would count."""
    w = World()
    w.discord.emit('guild_scheduled_event_create', scheduled_event(**told))
    w.discord.interest(555)
    w.discord.deliver()
    assert w.event.user_count == count
    with pytest.raises(AttributeError):  # A bot that counts too would count everybody twice
        w.event.user_count += 1


@pytest.mark.asyncio
async def test_number_of_interested_users_is_never_negative():
    """Discord can send the events of requests that overlap in the wrong order."""
    w = World()
    w.discord.emit('guild_scheduled_event_create', scheduled_event())
    w.discord.interest(555, added=False)
    w.discord.interest(555)
    w.discord.deliver(2)
    assert w.event.user_count == 0
    w.discord.deliver()
    assert w.event.user_count == 0
    w.discord.interest(556)
    w.discord.deliver()
    assert w.event.user_count == 1


@pytest.mark.asyncio
async def test_number_of_interested_users_is_zero_until_discord_tells_it():
    w = World(events=[scheduled_event()])
    w.discord.interest(555, added=False)
    w.discord.interest(2)
    w.discord.interest(556)
    w.discord.deliver()
    assert w.event.user_count == 0
    edited = await w.event.edit(name='new')
    assert edited.user_count == 0
    w.discord.emit('guild_scheduled_event_update', scheduled_event(user_count=7))
    w.discord.interest(555)
    w.discord.deliver()
    assert w.event.user_count == 8
