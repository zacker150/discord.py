"""Which view answers a click, which modal a submission, and how they end.

Most sections have the names of the bugs in specs/view-store/README.md, and so have their tests. These fail without the
bug's fix. The sections about a mistake that a fix could make come right after that fix. The last one shows behavior that
must stay.
"""

from __future__ import annotations

import asyncio
import datetime
import gc
import itertools
import threading
import time
import weakref

import aiohttp
import discord
import pytest

from fake_views import APP, CHANNEL, Clicks, Counter, Form, World, in_a_thread, on_fake_clock
from fakes.clock import run, settle, until
from fakes.http import Fault, memory
from fakes.messages import Invalid


# CancelledWait


@on_fake_clock
async def test_cancelled_wait_clicks_still_work(d):
    view = Clicks('ok')
    message = await d.send(view)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(view.wait(), 1)
    await d.click(message.id, 'ok')
    assert view.clicks == ['ok']


@on_fake_clock
async def test_cancelled_wait_the_view_still_times_out(d):
    view = Clicks('ok', timeout=10)
    await d.send(view)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(view.wait(), 1)
    await asyncio.sleep(10)
    assert view.timed_out
    assert d.anything_stored() == {}


@on_fake_clock
async def test_cancelled_wait_other_tasks_go_on_waiting(d):
    view = Clicks('ok')
    await d.send(view)
    one, two = asyncio.create_task(view.wait()), asyncio.create_task(view.wait())
    await settle()
    one.cancel()
    await settle()
    assert not two.done()
    view.stop()
    assert await two is False


# MadeOutsideLoop


@on_fake_clock
async def test_made_outside_loop_clicks_are_answered(d):
    view = in_a_thread(lambda: Clicks('ok'))
    message = await d.send(view)
    await d.click(message.id, 'ok')
    assert view.clicks == ['ok']


@on_fake_clock
async def test_made_outside_loop_it_times_out(d):
    view = in_a_thread(lambda: Clicks('ok', timeout=10))
    await d.send(view)
    await asyncio.sleep(11)
    assert view.timed_out
    assert d.anything_stored() == {}


@on_fake_clock
async def test_made_outside_loop_wait_after_stop_returns(d):
    view = in_a_thread(lambda: Clicks('ok'))
    await d.send(view)
    view.stop()
    assert view.is_finished()
    assert await asyncio.wait_for(view.wait(), 1) is False


@on_fake_clock
async def test_made_outside_loop_wait_after_the_submission_of_a_modal_returns(d):
    form = in_a_thread(Form)
    await d.send_modal(form)
    await d.submit()
    assert await asyncio.wait_for(form.wait(), 1) is False


@on_fake_clock
async def test_made_outside_loop_wait_after_each_send_of_a_modal(d):
    """FORM = Form() at import time. Every command sends it and waits for the submission."""
    form = in_a_thread(Form)
    for user_id in (1, 2, 1):
        await d.send_modal(form, user_id)
        waiter = asyncio.create_task(form.wait())
        await settle()
        assert not waiter.done()
        await d.submit(user_id)
        assert waiter.done() and waiter.result() is False
    assert form.submitted_by == [1, 2, 1]


@on_fake_clock
async def test_made_outside_loop_several_users_have_one_modal_and_each_command_waits(d):
    form = in_a_thread(Form)

    async def send(user_id):
        await d.send_modal(form, user_id)
        waiter = asyncio.create_task(form.wait())
        await settle()
        return waiter

    waiters = [await send(1), await send(2)]
    await d.submit(1)
    assert [w.done() for w in waiters] == [True, True]  # nobody can tell whose submission it was
    third = await send(3)
    await d.submit(2)
    assert third.done()
    await send(4)
    await d.submit(3)
    assert form.submitted_by == [1, 2, 3]


@on_fake_clock
async def test_made_outside_loop_a_modal_times_out_after_each_send(d):
    form = in_a_thread(lambda: Form(timeout=10))
    for times in (1, 2):
        await d.send_modal(form)
        assert not form.is_finished()
        assert await asyncio.wait_for(form.wait(), 11) is True
        await settle()
        assert form.timeouts == times
        assert d.anything_stored() == {}


@on_fake_clock
async def test_made_outside_loop_a_submission_after_the_timeout_is_dropped_until_the_modal_is_sent_again(d):
    form = in_a_thread(lambda: Form(timeout=10))
    await d.send_modal(form)
    await asyncio.sleep(11)
    await d.submit(1)
    assert form.submitted_by == []
    await d.send_modal(form, 2)
    await d.submit(1)
    assert form.submitted_by == [1]


# EndTakesOthers


@pytest.mark.parametrize('end', ['stop', 'timeout'])
@on_fake_clock
async def test_end_takes_others_clicks_reach_the_newer_view(d, end):
    old, new = Clicks('ok', timeout=10), Clicks('ok')
    message = await d.send(old)
    await message.edit(view=new)
    if end == 'stop':
        old.stop()
    await asyncio.sleep(11)
    assert old.timed_out is (end == 'timeout')
    await d.click(message.id, 'ok')
    assert new.clicks == ['ok']


@on_fake_clock
async def test_end_takes_others_the_newer_view_follows_its_message(d):
    old, new = Clicks('a'), Clicks('b')
    message = await d.send(old)
    await message.edit(view=new)
    old.stop()
    await d.disable(message.id)
    assert new.buttons['b'].disabled


@on_fake_clock
async def test_end_takes_others_a_newer_persistent_view_stays(d):
    old, new = Clicks('ok'), Clicks('ok')
    message = d.message_from_before_a_restart('ok')
    d.client.add_view(old)
    d.client.add_view(new)
    old.stop()
    await d.click(message, 'ok')
    assert new.clicks == ['ok']


@on_fake_clock
async def test_end_takes_others_a_form_that_was_opened_twice(d):
    """A user opens a form, closes it, and opens it again. The first one times out."""
    old, new = Form(timeout=10), Form()
    await d.send_modal(old)
    await d.send_modal(new)
    await asyncio.sleep(11)
    assert old.timeouts == 1
    await d.submit()
    assert new.submitted_by == [1]


# ModalCrossUser


@pytest.mark.parametrize('made', ['in the loop', 'at import time'])
@on_fake_clock
async def test_modal_cross_user_each_user_has_an_own_form(d, made):
    """Two modals with one custom_id. Those made at import time could be a form in two languages."""
    one, two = (Form() if made == 'in the loop' else in_a_thread(Form) for _ in range(2))
    await d.send_modal(one)
    await d.send_modal(two, 2)
    for user_id in (1, 2):
        await d.submit(user_id)
    assert (one.submitted_by, two.submitted_by) == ([1], [2])


@pytest.mark.parametrize('made', ['in the loop', 'at import time'])
@on_fake_clock
async def test_modal_cross_user_a_late_form_does_not_reach_the_form_of_another_user(d, made):
    one, two = Form(timeout=10), Form() if made == 'in the loop' else in_a_thread(Form)
    await d.send_modal(one)
    await asyncio.sleep(11)
    assert one.is_finished()
    await d.send_modal(two, 2)
    await d.submit(1)
    assert two.submitted_by == []


@on_fake_clock
async def test_modal_cross_user_a_modal_for_everyone_stays_after_a_form_of_one_user(d):
    everyone, own = Form(), Form()
    d.client.add_view(everyone)
    await d.send_modal(own)
    await d.submit(1)
    d.form_from_before_a_restart(everyone, 2)
    await d.submit(2)
    assert (own.submitted_by, everyone.submitted_by) == ([1], [2])


@on_fake_clock
async def test_modal_cross_user_a_modal_for_everyone_answers_the_same_user_later(d):
    """The user submits their own form, and then one that was open on another device since before a restart."""
    everyone, own = Form(), Form()
    d.client.add_view(everyone)
    old_form = d.form_from_before_a_restart(everyone)
    await d.send_modal(own)
    await d.submit()
    await d.submit(form=old_form)
    assert (own.submitted_by, everyone.submitted_by) == ([1], [1])


# KeptModals. The library keeps a modal as long as a submission can reach it.


@on_fake_clock
async def test_kept_modals_a_modal_that_only_a_user_has_open(d):
    submitted = []

    class Kept(Form):
        async def on_submit(self, interaction):
            submitted.append(interaction.user.id)

    await d.send_modal(Kept())
    gc.collect()
    await d.submit()
    assert submitted == [1]


@on_fake_clock
async def test_kept_modals_modals_with_an_id_of_their_own(d):
    """`id` is an attribute of the library, but a subclass may use the name too."""
    submitted = []

    class EditRecord(discord.ui.Modal, title='Edit'):
        text = discord.ui.Label(text='Text', component=discord.ui.TextInput(custom_id='text'))

        def __init__(self, record_id):
            super().__init__()
            self.id = record_id

        async def on_submit(self, interaction):
            submitted.append(interaction.user.id)

    for user_id in (1, 2):
        modal = EditRecord(42)
        await d.send_modal(modal, user_id)
        del modal
    gc.collect()
    for user_id in (1, 2):
        await d.submit(user_id)
    assert submitted == [1, 2]
    assert d.anything_stored() == {}


@on_fake_clock
async def test_kept_modals_a_closed_form_goes_when_the_user_gets_another_one(d):
    forms = []
    for _ in range(3):
        form = Form()
        await d.send_modal(form)
        forms.append(weakref.ref(form))
        del form
    await settle()
    gc.collect()
    assert [form() is not None for form in forms] == [False, False, True]
    assert len(d.store._modals) == 1


@on_fake_clock
async def test_kept_modals_a_closed_form_still_times_out(d):
    ended = []

    class Ends(Form):
        async def on_timeout(self):
            ended.append(self.timeout)

    for timeout in (10, 20):
        await d.send_modal(Ends(timeout=timeout))
    gc.collect()
    await asyncio.sleep(21)
    assert ended == [10, 20]
    assert d.anything_stored() == {}


@pytest.mark.parametrize('before', ['Client.clear', 'another client'])
@on_fake_clock
async def test_kept_modals_a_form_that_another_view_store_had_goes(d, before):
    form = Form()
    other = World() if before == 'another client' else d
    other.client.add_view(form)
    older_store = weakref.ref(other.store)
    if other is d:
        await d.restart()
    await d.send_modal(form)
    newer = Form()
    await d.send_modal(newer)
    assert list(d.store._modals.values()) == [newer]
    gc.collect()
    assert (older_store() is None) == (other is d)


@pytest.mark.parametrize('other_way', ['sent to another user', 'added for everyone'])
@on_fake_clock
async def test_kept_modals_a_form_that_can_be_reached_in_another_way_stays(d, other_way):
    submitted = []

    class Shared(Form):
        async def on_submit(self, interaction):
            submitted.append(interaction.user.id)

    form = Shared()
    await d.send_modal(form)
    if other_way == 'added for everyone':
        d.client.add_view(form)
        d.form_from_before_a_restart(form, 2)
    else:
        await d.send_modal(form, 2)
    del form
    own = Form()
    await d.send_modal(own)
    gc.collect()
    await d.submit(2)
    assert submitted == [2]


@on_fake_clock
async def test_kept_modals_a_form_that_was_let_go_can_be_sent_again(d):
    submitted = []

    class Again(Form):
        async def on_submit(self, interaction):
            submitted.append(interaction.user.id)

    form = Again()
    await d.send_modal(form)
    await d.send_modal(Form())
    await d.send_modal(form, 2)
    del form
    gc.collect()
    await d.submit(2)
    assert submitted == [2]


# OneMessageRemembered


@on_fake_clock
async def test_one_message_remembered_nothing_stays_after_the_end(d):
    view = Clicks('ok')
    for _ in range(3):
        await d.send(view)
    view.stop()
    assert d.anything_stored() == {}


@on_fake_clock
async def test_one_message_remembered_nothing_stays_of_a_removed_button(d):
    view = Clicks('a', 'b')
    first = await d.send(view)
    second = await d.send(view)
    view.remove_item(view.buttons['b'])
    await first.edit(view=view)
    await second.edit(view=view)
    view.stop()
    assert d.anything_stored() == {}


@on_fake_clock
async def test_one_message_remembered_a_persistent_view_takes_over_all_messages(d):
    view, persistent = Clicks('ok'), Clicks('ok')
    d.client.add_view(persistent)
    first = await d.send(view)
    await d.send(view)
    view.stop()
    await d.click(first.id, 'ok')
    assert persistent.clicks == ['ok']


# SharedDynamic


@on_fake_clock
async def test_shared_dynamic_a_registered_class_stays_for_another_view(d):
    d.client.add_dynamic_items(Counter)
    message = await d.send(Clicks(dynamic=[Counter(1)]))
    other = Clicks('ok', dynamic=[Counter(2)])
    await d.send(other)
    other.stop()
    await d.click(message.id, 'counter:1')
    assert Counter.clicks == ['counter:1']


@on_fake_clock
async def test_shared_dynamic_a_registered_class_stays_without_a_view(d):
    old_view = Clicks('ok', dynamic=[Counter(1)])
    old = await d.send(old_view)
    old_view.stop()
    d.client.add_dynamic_items(Counter)
    other = Clicks('ok', dynamic=[Counter(2)])
    await d.send(other)
    other.stop()
    await d.click(old.id, 'counter:1')
    assert Counter.clicks == ['counter:1']


@on_fake_clock
async def test_shared_dynamic_a_class_leaves_with_its_last_view(d):
    one, two = Clicks('ok', dynamic=[Counter(1)]), Clicks('ok', dynamic=[Counter(2)])
    await d.send(one)
    await d.send(two)
    one.stop()
    assert '_dynamic_items' in d.anything_stored()
    two.stop()
    assert d.anything_stored() == {}


@pytest.mark.parametrize('before', ['Client.clear', 'another client'])
@on_fake_clock
async def test_shared_dynamic_a_class_leaves_with_a_view_that_another_view_store_had(d, before):
    view = Clicks('ok', dynamic=[Counter(1)])
    other = World() if before == 'another client' else d
    other.client.add_view(view)
    older_store = weakref.ref(other.store)
    if other is d:
        await d.restart()
    d.client.add_view(view)
    gc.collect()
    assert (older_store() is None) == (other is d)
    view.stop()
    assert d.anything_stored() == {}


@pytest.mark.parametrize('how', ['stop', 'edit'])
@on_fake_clock
async def test_shared_dynamic_the_other_view_keeps_its_dynamic_button(d, how):
    one, two = Clicks('ok', dynamic=[Counter(1)]), Clicks('ok', dynamic=[Counter(2)])
    message = await d.send(one)
    other = await d.send(two)
    if how == 'stop':
        two.stop()
    else:
        two.remove_item(two.children[1])
        await other.edit(view=two)
    await d.click(message.id, 'counter:1')
    assert Counter.clicks == ['counter:1']


# TimeoutChange


@on_fake_clock
async def test_timeout_change_zero_means_no_timeout(d):
    """As in View(timeout=0)."""
    view = Clicks('ok', timeout=10)
    await d.send(view)
    view.timeout = 0
    await asyncio.sleep(100)
    assert not view.is_finished()


@on_fake_clock
async def test_timeout_change_shorter(d):
    view = Clicks('ok', timeout=60)
    await d.send(view)
    await asyncio.sleep(5)
    view.timeout = 10
    await asyncio.sleep(9)
    assert not view.is_finished()
    await asyncio.sleep(2)
    assert view.timed_out


@on_fake_clock
async def test_timeout_change_from_none(d):
    view = Clicks('ok', timeout=None)
    await d.send(view)
    view.timeout = 10
    await asyncio.sleep(11)
    assert view.timed_out


@on_fake_clock
async def test_timeout_change_to_none_and_back(d):
    view = Clicks('ok', timeout=10)
    await d.send(view)
    await settle()
    view.timeout = None
    await asyncio.sleep(20)
    view.timeout = 10
    await asyncio.sleep(11)
    assert view.timed_out


@on_fake_clock
async def test_timeout_change_view_that_was_added_before_the_client_ran(d):
    view = Clicks('ok')

    def module():
        other = World()
        other.client.add_view(view)
        return other

    async with in_a_thread(module).running() as started:
        view.timeout = 10
        await asyncio.sleep(11)
        assert view.timed_out
        assert started.anything_stored() == {}


@pytest.mark.parametrize('end', ['stop', 'timeout'])
@on_fake_clock
async def test_timeout_change_a_finished_view_does_not_keep_the_client(d, end):
    other = World()
    view = Clicks('ok', timeout=10)
    async with other.only_http():
        await other.send(view)
        if end == 'stop':
            view.stop()
        else:
            await asyncio.sleep(11)
    assert view.is_finished()
    gone = weakref.ref(other.state)
    del other
    await settle()
    gc.collect()
    assert gone() is None


# TimeoutFromAnotherThread. `view.timeout = x` can't restart the timer there. The new timeout counts when the old one runs out.


@on_fake_clock
async def test_timeout_from_another_thread_thread_without_an_event_loop(d):
    view = Clicks('ok', timeout=10)
    await d.send(view)
    await settle()
    in_a_thread(lambda: setattr(view, 'timeout', 100))
    await asyncio.sleep(50)
    assert not view.is_finished()
    await asyncio.sleep(51)
    assert view.timed_out
    assert d.anything_stored() == {}


@pytest.mark.parametrize('client', ['started', 'only HTTP'])
@pytest.mark.parametrize('ends', [True, False])
@on_fake_clock
async def test_timeout_from_another_thread_thread_with_an_event_loop(d, ends, client):
    """A job in asyncio.run, whose loop ends, or a web dashboard, whose loop goes on."""
    ran_in = []

    class Here(Clicks):
        async def on_timeout(self):
            ran_in.append(threading.current_thread())

    view = Here('ok', timeout=10)
    world = World()
    async with world.running() if client == 'started' else world.only_http():
        await world.send(view)
        await settle()
        waiter = asyncio.create_task(view.wait())

        async def shorten():
            view.timeout = 5

        if ends:
            in_a_thread(lambda: asyncio.run(shorten()))
            await asyncio.sleep(11)
        else:
            other = asyncio.new_event_loop()
            thread = threading.Thread(target=other.run_forever)
            thread.start()
            try:
                asyncio.run_coroutine_threadsafe(shorten(), other).result()
                await asyncio.sleep(11)
            finally:
                other.call_soon_threadsafe(other.stop)
                thread.join()
                other.close()
        assert ran_in == [threading.current_thread()]
        assert await asyncio.wait_for(waiter, 1) is True
        assert world.anything_stored() == {}


@on_fake_clock
async def test_timeout_from_another_thread_view_without_a_timeout(d):
    """No timer runs, so there is nothing that could notice the new timeout."""
    view = Clicks('ok', timeout=None)
    await d.send(view)

    async def shorten():
        view.timeout = 5

    in_a_thread(lambda: asyncio.run(shorten()))
    await asyncio.sleep(11)
    assert not view.is_finished()


@on_fake_clock
async def test_timeout_from_another_thread_view_that_was_added_before_the_client_ran(d):
    view = Clicks('ok')
    started = in_a_thread(World)
    in_a_thread(lambda: started.client.add_view(view))

    async def shorten():
        view.timeout = 5
        assert asyncio.all_tasks() == {asyncio.current_task()}  # no timer in this loop
        return True

    async with started.running():
        assert in_a_thread(lambda: asyncio.run(shorten()))
        message = started.message_from_before_a_restart('ok')
        await started.click(message, 'ok')
        assert view.clicks == ['ok']
        view.timeout = 10  # in the client's loop, so the timer starts
        await asyncio.sleep(11)
        assert view.timed_out


# UnguardedEdit


@pytest.mark.parametrize('route', ['edit_original_response', 'followup'])
@on_fake_clock
async def test_unguarded_edit_the_view_that_is_replaced_keeps_its_labels(d, route):
    """Two pages of a menu, whose buttons have the same custom_id. The gateway is faster than the answer."""
    d.leave_out_message_ids()
    one, two = Clicks('next'), Clicks('next')
    one.buttons['next'].label, two.buttons['next'].label = 'to page 2', 'to page 1'
    message = await d.send(one)
    interaction = await d.click(message.id, 'next')
    await interaction.response.defer()
    if route == 'followup':
        edit, gate = await d.held(interaction.followup.edit_message(message.id, view=two))
    else:
        edit, gate = await d.held(interaction.edit_original_response(view=two))
    gate.set()
    await edit
    assert one.buttons['next'].label == 'to page 2'


@on_fake_clock
async def test_unguarded_edit_edit_after_a_deferred_click(d):
    d.leave_out_message_ids()
    view = Clicks('ok')
    message = await d.send(view)
    interaction = await d.click(message.id, 'ok')
    await interaction.response.defer()
    edit = lambda: interaction.edit_original_response(view=view)  # noqa: E731
    assert await d.keeps_its_label(view, message.id, edit, 'first')
    assert await d.keeps_its_label(view, message.id, edit, 'second')


@on_fake_clock
async def test_unguarded_edit_edit_of_a_reply_to_a_click(d):
    """Only the answer to `send_message` names the message."""
    view = Clicks('ok')
    other = await d.send(Clicks('open'))
    interaction = await d.click(other.id, 'open')
    reply = await interaction.response.send_message(view=view)
    assert await d.keeps_its_label(view, reply.message_id, lambda: interaction.edit_original_response(view=view))


@on_fake_clock
async def test_unguarded_edit_second_edit_after_a_deferred_command(d):
    """Only the answer to the first edit names the message."""
    d.leave_out_message_ids()
    view = Clicks('ok')
    interaction = await d.command()
    await interaction.response.defer()
    reply = await interaction.edit_original_response(view=view)
    assert await d.keeps_its_label(view, reply.id, lambda: interaction.edit_original_response(view=view))


@on_fake_clock
async def test_unguarded_edit_edit_of_a_fetched_reply(d):
    """Only the answer to `original_response` names the message as the reply."""
    d.leave_out_message_ids()
    view = Clicks('ok')
    interaction = await d.command()
    await interaction.response.defer()
    await interaction.followup.send(view=view)
    reply = await interaction.original_response()
    assert await d.keeps_its_label(view, reply.id, lambda: reply.edit(view=view))


@on_fake_clock
async def test_unguarded_edit_edit_of_a_webhook_message(d):
    """Such as `interaction.followup.send` returns."""
    view = Clicks('ok')
    interaction = await d.command()
    await interaction.response.defer()
    message = await interaction.followup.send(view=view, wait=True)
    assert await d.keeps_its_label(view, message.id, lambda: message.edit(view=view))


# OverlappingEdits


@on_fake_clock
async def test_overlapping_edits_update_of_the_first_edit_during_the_second(d):
    view = Clicks('ok')
    message = await d.send(view)
    view.buttons['ok'].label = '1'
    await message.edit(view=view)  # tells the library Discord's rate limit, so that two edits can overlap
    await d.delay_updates()
    first, first_gate = await d.held(message.edit(view=view))
    view.buttons['ok'].label = '2'
    second, second_gate = await d.held(message.edit(view=view))
    first_gate.set()
    await first
    await d.update_arrives()
    assert view.buttons['ok'].label == '2'
    second_gate.set()
    await second
    await d.updates_arrive()
    await d.disable(message.id)
    assert view.buttons['ok'].disabled  # it follows its message again


# CommandReplyUntracked


@on_fake_clock
async def test_command_reply_untracked_a_view_in_a_reply_follows_its_message(d):
    """Discord's updates of a reply to a command have a field `interaction`."""
    view = Clicks('ok')
    interaction = await d.command()
    reply = await interaction.response.send_message(view=view)
    d.name_the_interaction(reply.message_id)
    await d.disable(reply.message_id)
    assert view.buttons['ok'].disabled


# NoMessageId


@pytest.mark.parametrize('route', ['webhook', 'webhook that waits', 'reply without the ID of its message'])
@on_fake_clock
async def test_no_message_id_clicks_reach_the_view_of_their_message(d, route):
    """The bot sends two messages whose buttons have the same custom_id, and a user clicks the first one."""
    d.leave_out_message_ids()
    views = Clicks('ok'), Clicks('ok')
    webhook = await d.webhook()
    for view in views:
        if route.startswith('webhook'):
            await webhook.send('menu', view=view, wait=route == 'webhook that waits')
        else:
            await (await d.command()).response.send_message('menu', view=view)
    first, second = d.messages
    await d.click(first)
    assert [view.clicks for view in views] == [['ok'], []]
    assert all(d.store.is_message_tracked(int(message)) for message in (first, second))  # the views follow their messages


@on_fake_clock
async def test_no_message_id_a_persistent_view_stays(d):
    """It answers a message from before a restart, also while and after a webhook message has the same button."""
    persistent, other = Clicks('ok'), Clicks('ok', timeout=10)
    d.client.add_view(persistent)
    old = d.message_from_before_a_restart('ok')
    await (await d.webhook()).send('menu', view=other)
    await d.click(old)
    await asyncio.sleep(11)
    assert other.timed_out
    await d.click(old)
    assert (persistent.clicks, other.clicks) == (['ok', 'ok'], [])


@on_fake_clock
async def test_no_message_id_a_webhook_waits_only_for_a_message_with_buttons(d):
    """Discord reports that it couldn't save a message only to those who wait."""
    webhook = await d.webhook()
    d.rest.save_quiet = False  # Discord saves only the messages of requests that wait
    link = discord.ui.View().add_item(discord.ui.Button(label='link', url='https://example.com'))
    for view in (discord.utils.MISSING, link):
        assert await webhook.send('menu', view=view) is None
    assert not d.messages
    assert await webhook.send('menu', view=Clicks('ok')) is None
    assert len(d.messages) == 1


@pytest.mark.parametrize('wait', [False, True])
@on_fake_clock
async def test_no_message_id_a_webhook_message_with_a_poll(d, wait):
    webhook, view = await d.webhook(), Clicks('ok')
    poll = discord.Poll('question', datetime.timedelta(hours=1)).add_answer(text='answer')
    await webhook.send(poll=poll, view=view, wait=wait)
    (message_id,) = d.messages
    assert poll.message is not None and poll.message.id == int(message_id)
    await d.click(message_id)
    assert view.clicks == ['ok']


@pytest.mark.parametrize('end', ['before the send', 'during the send'])
@on_fake_clock
async def test_no_message_id_a_finished_view_is_not_stored(d, end):
    webhook, view = await d.webhook(), Clicks('ok')
    if end == 'before the send':
        view.stop()
        await webhook.send('menu', view=view)
    else:
        sending, gate = await d.held(webhook.send('menu', view=view))
        view.stop()
        gate.set()
        await sending
    assert len(d.messages) == 1 and not view.is_dispatching()
    assert not d.anything_stored()


# LostFormReply


CALLBACK = ('POST', '/interactions/.*/callback')
LOST = {
    'server error, then refused': lambda: [Fault(502, after=True, only=CALLBACK)],
    'server errors': lambda: [Fault(502, after=n == 0, only=CALLBACK) for n in range(5)],
    'lost connection': lambda: [Fault('drop', after=True, only=CALLBACK)],
}


@pytest.mark.parametrize('made', ['in the loop', 'at import time'])
@pytest.mark.parametrize('how', [*LOST, 'cancelled'])
@on_fake_clock
async def test_lost_form_reply_the_new_form_gets_its_text(d, how, made):
    """A user closes a form and opens another one with the same custom_id. The bot gets an error, but the form opens."""
    old, new = Form(), Form() if made == 'in the loop' else in_a_thread(Form)
    await d.send_modal(old)
    interaction = await d.command()
    if how == 'cancelled':
        sending, _ = await d.held(interaction.response.send_modal(new))
        sending.cancel()
        await asyncio.wait([sending])
    else:
        d.rest.plans.extend(LOST[how]())
        if how == 'server error, then refused':
            d.rest.expect(400)
        with pytest.raises((discord.HTTPException, aiohttp.ClientError)):
            await interaction.response.send_modal(new)
        if how == 'server error, then refused':
            d.api.assert_clean(40060)  # the second try, because the first one had opened the form
    await d.submit()
    assert (old.submitted_by, new.submitted_by) == ([], [1])
    assert new.is_finished() and not d.store._modals.keys() - {id(old)}


@on_fake_clock
async def test_lost_form_reply_the_form_times_out(d):
    form = Form(timeout=10)
    d.rest.plans.append(Fault('drop', after=True, only=CALLBACK))
    with pytest.raises(aiohttp.ClientError):
        await d.send_modal(form)
    await asyncio.sleep(11)
    assert form.timeouts == 1
    assert not d.anything_stored()


@on_fake_clock
async def test_lost_form_reply_a_refused_form_changes_nothing(d):
    """The older form may still be open on another device."""
    old, new = Form(), Form(timeout=10)
    await d.send_modal(old)
    form = next(reversed(d.api.responses))
    interaction = await d.command()
    d.rest.plans.append(Fault(400, only=CALLBACK))
    with pytest.raises(discord.HTTPException):
        await interaction.response.send_modal(new)
    assert not new.is_dispatching()
    await d.submit(form=form)
    await asyncio.sleep(11)
    assert (old.submitted_by, new.submitted_by, new.timeouts) == ([1], [], 0)


@on_fake_clock
async def test_lost_form_reply_an_ended_form_is_not_stored(d):
    """The app stops the modal while it is on its way."""
    form = Form()
    sending, gate = await d.held((await d.command()).response.send_modal(form))
    form.stop()
    sending.cancel()
    await asyncio.wait([sending])
    assert not d.anything_stored() and form.is_finished()


# ClosedLoop


def in_two_event_loops(before, after):
    """Runs a client, closes it, and runs it again, each time in an event loop of its own. So do two calls of Client.run."""
    d = World()

    async def life(use):
        with memory(d.rest):
            if d.client.is_closed():
                d.client.clear()
            await d.client.login(d.gateway.token)
            d.channel = d.client.get_partial_messageable(CHANNEL)
            await use(d)
            await d.client.close()

    for number, use in enumerate((before, after)):
        run(life(use), start=1000 * number, patch_datetime=True)


async def stop_waiting(view):
    """What happens to a task that waits for a view when the event loop ends."""
    waiting = asyncio.create_task(view.wait())
    await settle()
    waiting.cancel()
    await asyncio.wait([waiting])
    assert waiting.cancelled()


@pytest.mark.parametrize('kind', [lambda: Clicks('ok'), Form], ids=['view', 'modal'])
def test_closed_loop_wait_and_stop_work_in_the_next_one(kind):
    view = in_a_thread(kind)

    async def before(d):
        d.client.add_view(view)
        await stop_waiting(view)

    async def after(d):
        d.client.add_view(view)
        waiting = asyncio.create_task(view.wait())
        await settle()
        assert not waiting.done()
        view.stop()
        assert await waiting is False
        assert not view.is_dispatching() and not d.anything_stored()

    in_two_event_loops(before, after)


def test_closed_loop_a_view_can_be_stopped_after_it():
    view = Clicks('ok')

    async def before(d):
        d.client.add_view(view)
        await stop_waiting(view)

    async def after(d):
        view.stop()
        assert view.is_finished() and not view.is_dispatching()
        assert await view.wait() is False

    in_two_event_loops(before, after)


def test_closed_loop_a_view_times_out_in_the_next_one():
    view = Clicks('ok', timeout=10)

    async def before(d):
        await d.send(view)
        await stop_waiting(view)

    async def after(d):
        await d.send(view)
        assert await view.wait() is True
        await settle()
        assert view.timed_out

    in_two_event_loops(before, after)


@pytest.mark.parametrize('action', ['stop', 'store'])
def test_closed_loop_it_left_the_timer_behind(action):
    """asyncio.run cancels all tasks before it closes its loop. A program that runs a loop by hand may not do that."""
    view = Clicks('ok', timeout=10)
    client = World().client

    async def store():
        client._connection.store_view(view, 1)
        await asyncio.sleep(0)

    loops = [asyncio.new_event_loop() for _ in range(2)]
    loops[0].run_until_complete(store())
    (timer,) = asyncio.all_tasks(loops[0])
    loops[0].close()
    if action == 'store':
        loops[1].run_until_complete(store())
        assert len(asyncio.all_tasks(loops[1])) == 1
        loops[1].run_until_complete(asyncio.sleep(0, view.stop()))
    else:
        view.stop()
    loops[1].close()
    assert view.is_finished() and not view.is_dispatching()
    timer._log_destroy_pending = False  # asyncio would write this to the log, rightly


# FailedSubmit


class Failing(Form):
    """A form whose handlers are given by the test."""

    def __init__(self, on_submit, on_error=None, allow=True, **kwargs):
        super().__init__(**kwargs)
        self.handlers = on_submit, on_error
        self.allow = allow

    async def interaction_check(self, interaction):
        if self.allow == 'fails':
            raise RuntimeError('on purpose')
        return self.allow

    async def on_submit(self, interaction):
        await super().on_submit(interaction)
        await self.handlers[0](interaction)

    async def on_error(self, interaction, error):
        if self.handlers[1] is not None:
            await self.handlers[1](interaction)


async def nothing(interaction):
    pass


async def fail(interaction):
    raise RuntimeError('on purpose')


async def cancelled(interaction):
    raise asyncio.CancelledError


async def answer(interaction):
    await interaction.response.send_message('an answer')


async def defer(interaction):
    await interaction.response.defer(thinking=True)


async def followed_by(interaction, *handlers):
    for handler in handlers:
        await handler(interaction)


def both(*handlers):
    return lambda interaction: followed_by(interaction, *handlers)


@pytest.mark.parametrize(
    ('on_submit', 'on_error'),
    [
        pytest.param(both(answer, fail), nothing, id='answer, then error'),
        pytest.param(both(defer, fail), nothing, id='deferral, then error'),
        pytest.param(both(answer, cancelled), nothing, id='answer, then cancelled'),
        pytest.param(fail, answer, id='answer in on_error'),
        pytest.param(fail, defer, id='deferral in on_error'),
        pytest.param(fail, both(answer, fail), id='answer, then error in on_error'),
        pytest.param(fail, both(answer, cancelled), id='answer, then cancelled in on_error'),
    ],
)
@on_fake_clock
async def test_failed_submit_an_answered_form_ends(d, on_submit, on_error):
    form = Failing(on_submit, on_error)
    await d.send_modal(form)
    waiting = asyncio.create_task(form.wait())
    await submit_and_ignore_errors(d)
    assert waiting.done() and waiting.result() is False
    assert not d.anything_stored()


async def submit_and_ignore_errors(d, user_id=1):
    """asyncio reports an error of on_error when the task is collected."""
    asyncio.get_running_loop().set_exception_handler(lambda loop, context: None)
    await d.submit(user_id)
    gc.collect()


@pytest.mark.parametrize('how', [*LOST, 'answered by another program', 'under way'])
@on_fake_clock
async def test_failed_submit_a_form_that_may_be_answered_ends(d, how):
    """The reported case: Discord accepted the answer and closed the form, but the bot got an error."""
    tasks = []

    async def on_submit(interaction):
        if how == 'answered by another program':
            d.api.handle('POST', callback(interaction), {}, {'type': 5}, time.time)
        if how == 'under way':
            tasks.extend(await d.held(answer(interaction)))
            raise RuntimeError('on purpose')
        await answer(interaction)

    form = Failing(on_submit)
    await d.send_modal(form)
    waiting = asyncio.create_task(form.wait())
    d.rest.plans.extend(LOST.get(how, list)())
    refused = how in ('server error, then refused', 'answered by another program')
    if refused:
        d.rest.expect(400)
    await d.submit()
    await asyncio.sleep(30)  # the library tries again after a second, and three more times
    if refused:
        d.api.assert_clean(40060)
    if tasks:
        tasks[1].set()
        await tasks[0]
    assert waiting.done() and waiting.result() is False
    assert not d.anything_stored()


def callback(interaction):
    return f'/interactions/{interaction.id}/{interaction.token}/callback'


async def refused(interaction):
    """Discord refuses the answer, so the user gets none."""
    with pytest.raises(discord.HTTPException):
        await answer(interaction)
    await fail(interaction)


@pytest.mark.parametrize('made', ['in the loop', 'at import time'])
@pytest.mark.parametrize(
    ('first', 'on_error'),
    [
        pytest.param(fail, None, id='error'),
        pytest.param(cancelled, None, id='cancelled'),
        pytest.param(fail, fail, id='error in on_error'),
        pytest.param(refused, None, id='refused answer'),
    ],
)
@on_fake_clock
async def test_failed_submit_the_user_submits_an_unanswered_form_again(d, first, on_error, made):
    """Discord keeps the form open then, and says "Something went wrong. Try again."."""
    handlers = [answer, first]
    make = lambda: Failing(lambda interaction: handlers.pop()(interaction), on_error)  # noqa: E731
    form = make() if made == 'in the loop' else in_a_thread(make)
    await d.send_modal(form)
    waiting = asyncio.create_task(form.wait())
    await settle()
    if first is refused:
        d.rest.plans.append(Fault(400, only=CALLBACK))
    await submit_and_ignore_errors(d)
    assert not waiting.done() and not form.is_finished() and form.is_dispatching()
    await d.submit()
    assert form.submitted_by == [1, 1]
    assert waiting.done() and waiting.result() is False
    assert not d.anything_stored()


@pytest.mark.parametrize('allow', [False, 'fails'])
@on_fake_clock
async def test_failed_submit_a_form_goes_on_if_its_check_refuses_the_submission(d, allow):
    form = Failing(answer, allow=allow)
    await d.send_modal(form)
    await d.submit()
    assert not form.is_finished() and form.is_dispatching()
    form.allow = True
    await d.submit()
    assert form.is_finished() and form.submitted_by == [1]


class Checked(Form):
    """A form that answers every submission. Its check refuses user 2, and a bad text."""

    def __init__(self, refuse):
        super().__init__()
        self.refuse = refuse

    async def interaction_check(self, interaction):
        if interaction.user.id != 2 and self.text.component.value != 'bad':
            return True
        if self.refuse == 'raises':
            raise RuntimeError('on purpose')
        await interaction.response.send_message('refused')
        return False

    async def on_error(self, interaction, error):
        await interaction.response.send_message('refused')

    async def on_submit(self, interaction):
        await super().on_submit(interaction)
        await interaction.response.send_message('an answer')


@pytest.mark.parametrize('refuse', ['returns False', 'raises'])
@on_fake_clock
async def test_failed_submit_wait_does_not_return_a_refused_text(d, refuse):
    """After `if await modal.wait(): return`, an app uses the text. It must not be one that the check refused.

    So the modal goes on, although the answer closed it on the screen. This one ends when the user opens it again.
    """
    form = Checked(refuse)
    await d.send_modal(form)
    waiting = asyncio.create_task(form.wait())
    await d.submit(text='bad')
    assert not waiting.done() and form.is_dispatching() and form.submitted_by == []
    await d.send_modal(form)
    await d.submit(text='good')
    assert waiting.done() and waiting.result() is False
    assert form.text.component.value == 'good' and form.submitted_by == [1]


@pytest.mark.parametrize('refuse', ['returns False', 'raises'])
@pytest.mark.parametrize('how', ['sent to both', 'added for everyone'])
@on_fake_clock
async def test_failed_submit_a_refused_user_does_not_end_the_form_of_another(d, how, refuse):
    """Somebody who isn't allowed to use a form must not be able to switch it off."""
    form = in_a_thread(lambda: Checked(refuse))
    forms = {}
    if how == 'added for everyone':
        d.client.add_view(form)
        forms = {user: d.form_from_before_a_restart(form, user) for user in (1, 2)}
    else:
        for user in (1, 2):
            await d.send_modal(form, user)
    await d.submit(2, form=forms.get(2))
    assert form.is_dispatching() and form.submitted_by == []
    await d.submit(1, form=forms.get(1))
    assert form.submitted_by == [1] and form.is_finished()


@pytest.mark.parametrize('refused', ['both', 'the first'])
@on_fake_clock
async def test_failed_submit_two_answers_at_once_are_refused(d, refused):
    """on_submit starts two answers, which the library sends one after the other. If Discord refuses both, nobody has
    answered. If on_submit fails while the second one is on its way, the user may get it."""
    asyncio.get_running_loop().set_exception_handler(lambda loop, context: None)
    answers, ends = {}, '12' if refused == 'both' else '1'

    async def on_submit(interaction):
        if len(form.submitted_by) == 2:
            return await answer(interaction)
        for number in '12':
            gate = asyncio.Event()
            d.rest.plans.append(Fault(400 if number in ends else None, gate=gate, only=CALLBACK))
            answers[number] = asyncio.create_task(answer(interaction)), gate
            await settle()
        for number in ends:
            task, gate = answers[number]
            gate.set()
            await asyncio.wait([task])
            assert isinstance(task.exception(), discord.HTTPException)
        raise RuntimeError('on purpose')

    form = Failing(on_submit)
    await d.send_modal(form)
    waiting = asyncio.create_task(form.wait())
    await d.submit()
    await asyncio.sleep(1)
    if refused == 'both':
        assert not waiting.done() and form.is_dispatching()
        await d.submit()
        assert form.submitted_by == [1, 1]
    assert waiting.done() and waiting.result() is False
    for task, gate in answers.values():
        gate.set()
        await asyncio.wait([task])
    assert not d.anything_stored()


@pytest.mark.parametrize('first_ends', ['during the second', 'after the second'])
@on_fake_clock
async def test_failed_submit_overlapping_submissions(d, first_ends):
    """The first one takes so long that the user tries again. It fails without an answer, which changes nothing."""
    gates = [asyncio.Event(), asyncio.Event()]

    async def on_submit(interaction):
        if len(form.submitted_by) == 1:
            await gates[0].wait()
            raise RuntimeError('on purpose')
        await gates[1].wait()
        await answer(interaction)

    form = Failing(on_submit)
    await d.send_modal(form)
    waiting = asyncio.create_task(form.wait())
    for _ in range(2):
        await d.submit()
    assert form.submitted_by == [1, 1]
    if first_ends == 'during the second':
        gates[0].set()
        await settle()
        assert not waiting.done() and form.is_dispatching()
        gates[1].set()
        await settle()
    else:
        gates[1].set()
        await settle()
        assert waiting.done() and not form.is_dispatching()
        gates[0].set()
        await settle()
    assert waiting.done() and form.is_finished() and not form.is_dispatching()
    assert not d.anything_stored()


@pytest.mark.parametrize('order', ['1122', '1212', '1221'])
@on_fake_clock
async def test_failed_submit_two_submissions_end_like_those_of_the_model(d, order):
    """Every pair of ends that ModalStore.tla has, in every order: `order` has the start and the end of each submission.

    The form ends with the first submission that succeeds or that may be answered. Nothing else changes it.
    """
    ends = {
        'FinishSubmit': both(answer),
        'CheckRefuses': None,
        'Fail, given': both(answer, fail),
        'Fail, none': fail,
        'Fail, unclear': both(lose_the_reply(d), fail),
    }
    asyncio.get_running_loop().set_exception_handler(lambda loop, context: None)
    for pair in itertools.product(ends, repeat=2):
        gates = {}

        class Scripted(Form):
            async def interaction_check(self, interaction):
                number = str(len(gates) + 1)
                gates[number] = asyncio.Event()
                await gates[number].wait()
                interaction.extras['end'] = ends[pair[int(number) - 1]]
                return interaction.extras['end'] is not None

            async def on_submit(self, interaction):
                await interaction.extras['end'](interaction)

        form = Scripted()
        await d.send_modal(form)
        waiting = asyncio.create_task(form.wait())
        started, over = set(), False
        for number in order:
            if number not in started:
                started.add(number)
                if over:
                    with pytest.raises(Invalid, match='The modal is closed'):
                        await d.submit()
                else:
                    await d.submit()
                    assert number in gates, (pair, number)
            elif number in gates:
                gates[number].set()
                await settle()
                over = over or pair[int(number) - 1] not in ('CheckRefuses', 'Fail, none')
            assert (waiting.done(), form.is_finished(), form.is_dispatching()) == (over, over, not over), (pair, number)
        form.stop()
        assert await waiting is False
        assert not d.anything_stored()


def lose_the_reply(d):
    async def lost(interaction):
        d.rest.plans.append(Fault('drop', after=True, only=CALLBACK))
        with pytest.raises(aiohttp.ClientError):
            await answer(interaction)

    return lost


# Known limits, and behavior that looks like a bug


@on_fake_clock
async def test_a_click_before_the_answer_to_the_send_is_lost(d):
    view = Clicks('ok')
    sending, gate = await d.held(d.send(view))
    (message_id,) = d.messages
    await d.click(message_id, 'ok')
    gate.set()
    await sending
    assert view.clicks == []
    await d.click(message_id, 'ok')
    assert view.clicks == ['ok']


@on_fake_clock
async def test_two_edits_at_once_answered_in_reverse_order(d):
    one, two = Clicks('ok'), Clicks('ok')
    message = await d.send(Clicks('ok'))
    await message.edit(content='text')  # tells the library Discord's rate limit, so that two edits can overlap
    first, first_gate = await d.held(message.edit(view=one))
    second, second_gate = await d.held(message.edit(view=two))
    second_gate.set()
    await second
    first_gate.set()
    await first
    await d.click(message.id, 'ok')  # The message shows `two`.
    assert (one.clicks, two.clicks) == (['ok'], [])


@on_fake_clock
async def test_two_forms_at_once_answered_in_reverse_order(d):
    """One user runs two commands within moments. The text goes to the form whose answer came last, not to the one on top."""
    one, two = Form(), Form()
    commands = [await d.command() for _ in range(2)]
    first, first_gate = await d.held(commands[0].response.send_modal(one))
    second, second_gate = await d.held(commands[1].response.send_modal(two))
    second_gate.set()
    await second
    first_gate.set()
    await first
    await d.submit()
    assert (one.submitted_by, two.submitted_by) == ([1], [])


@pytest.mark.parametrize('end', ['stop', 'timeout'])
@on_fake_clock
async def test_a_view_that_ends_while_its_message_is_sent_is_not_stored(d, end):
    view = Clicks('ok', timeout=10)
    first = await d.send(view)
    editing, gate = await d.held(first.edit(view=view))
    view.stop() if end == 'stop' else await asyncio.sleep(11)
    gate.set()
    await editing
    assert view.is_finished()
    assert d.anything_stored() == {}


@on_fake_clock
async def test_a_replaced_view_goes_on_until_it_times_out(d):
    old = Clicks('ok', timeout=10)
    message = await d.send(old)
    await message.edit(view=None)
    assert not old.is_finished()
    await asyncio.sleep(11)
    assert old.timed_out
    assert d.anything_stored() == {}


@on_fake_clock
async def test_a_closed_modal_is_kept_until_it_times_out(d):
    form = Form(timeout=10)
    await d.send_modal(form)
    assert not form.is_finished()
    await asyncio.sleep(11)
    assert form.is_finished()
    assert d.anything_stored() == {}


@on_fake_clock
async def test_a_removed_button_is_answered_until_the_edit_is_done_but_not_dispatched(d):
    view = Clicks('a', 'b')
    message = await d.send(view)
    view.remove_item(view.buttons['b'])
    await d.click(message.id, 'b')
    assert view.clicks == []
    view.stop()
    assert d.anything_stored() == {}


@on_fake_clock
async def test_a_dynamic_click_does_not_reach_the_view_it_was_sent_with(d):
    view = Clicks('ok', dynamic=[Counter(1)])
    message = await d.send(view)
    await d.click(message.id, 'counter:1')
    assert Counter.clicks == ['counter:1']
    assert view.clicks == []


@on_fake_clock
async def test_dynamic_items_alone_on_a_message_work_after_the_view_ends(d):
    view = Clicks(dynamic=[Counter(1)])
    message = await d.send(view)
    view.stop()
    await d.click(message.id, 'counter:1')
    assert Counter.clicks == ['counter:1']
    assert set(d.anything_stored()) <= {'_dynamic_items', '_dynamic_item_uses'}


@on_fake_clock
async def test_a_view_no_longer_follows_updates_after_a_failed_edit(d):
    view = Clicks('ok')
    message = await d.send(view)
    d.rest.plans.append(Fault(503))
    with pytest.raises(discord.DiscordServerError):
        await message.edit(view=Clicks('other'))
    await d.click(message.id, 'ok')
    assert view.clicks == ['ok']
    await d.disable(message.id)
    assert not view.buttons['ok'].disabled


@on_fake_clock
async def test_a_view_with_only_links_does_not_time_out(d):
    view = discord.ui.View(timeout=10)
    view.add_item(discord.ui.Button(label='link', url='https://example.com'))
    await d.send(view)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(view.wait(), 100)


@on_fake_clock
async def test_a_view_with_only_links_times_out_if_send_message_sent_it(d):
    view = Clicks(timeout=10)
    view.add_item(discord.ui.Button(label='link', url='https://example.com'))
    interaction = await d.command()
    await interaction.response.send_message(view=view)
    assert await asyncio.wait_for(view.wait(), 11) is True


@on_fake_clock
async def test_setting_the_timeout_to_zero_does_not_end_the_view(d):
    view = Clicks('ok', timeout=None)
    await d.send(view)
    view.timeout = 0
    await asyncio.sleep(100)
    assert not view.is_finished()


@on_fake_clock
async def test_a_view_made_with_timeout_zero_does_not_time_out(d):
    view = Clicks('ok', timeout=0)
    await d.send(view)
    await asyncio.sleep(100)
    assert not view.is_finished()


@on_fake_clock
async def test_one_modal_object_submitted_twice_at_once_mixes_the_text(d):
    """A modal keeps the submitted text on itself, so it's made for one submission."""
    arrived, seen = [], []

    class Slow(Form):
        async def interaction_check(self, interaction):
            arrived.append(interaction.user.id)
            await until(lambda: len(arrived) == 2)
            return True

        async def on_submit(self, interaction):
            seen.append((interaction.user.id, self.text.component.value))

    modal = Slow()
    d.client.add_view(modal)
    for user_id in (1, 2):
        d.form_from_before_a_restart(modal, user_id)
    await asyncio.gather(*(d.submit(user_id, text=f'from {user_id}') for user_id in (1, 2)))
    assert sorted(seen) == [(1, 'from 2'), (2, 'from 2')]


@on_fake_clock
async def test_a_modal_made_at_import_time_can_be_sent_and_submitted_any_number_of_times(d):
    form = in_a_thread(Form)
    for user_id in (1, 2, 1, 3):
        await d.send_modal(form, user_id)
        await d.submit(user_id)
    assert form.submitted_by == [1, 2, 1, 3]
    assert d.anything_stored() == {}


@on_fake_clock
async def test_an_import_time_modal_that_is_sent_again_answers_all_users_who_have_it_open(d):
    form = in_a_thread(Form)
    for user_id in (1, 2):
        await d.send_modal(form, user_id)
    await d.submit(1)
    await d.send_modal(form, 3)
    await d.submit(2)
    await d.send_modal(form, 4)
    await d.submit(3)
    assert form.submitted_by == [1, 2, 3]


@on_fake_clock
async def test_a_submission_of_an_import_time_modal_ends_it_until_it_is_sent_again(d):
    form = in_a_thread(Form)
    for user_id in (1, 2):
        await d.send_modal(form, user_id)
    for user_id in (1, 2):
        await d.submit(user_id)
    assert form.submitted_by == [1]


@on_fake_clock
async def test_an_import_time_modal_may_end_while_it_is_sent_to_another_user(d):
    form = in_a_thread(Form)
    await d.send_modal(form)
    interaction = await d.command(2)
    sending, gate = await d.held(interaction.response.send_modal(form))
    await d.submit(1)
    gate.set()
    await sending
    await d.submit(2)
    assert form.submitted_by == [1, 2]


@on_fake_clock
async def test_an_import_time_modal_can_be_added_again(d):
    """An app may call add_view in on_ready, which runs again after a reconnect."""
    form = in_a_thread(Form)
    for user_id in (1, 2):
        d.client.add_view(form)
        d.form_from_before_a_restart(form, user_id)
        await d.submit(user_id)
    assert form.submitted_by == [1, 2]


@on_fake_clock
async def test_overlapping_edits_of_a_reply_to_a_command(d):
    """Two users click at almost the same time. Each click relabels the button and edits the message."""
    view = Clicks('ok')
    interaction = await d.command()
    reply = await interaction.response.send_message(view=view)
    d.name_the_interaction(reply.message_id)
    one, two = await d.click(reply.message_id, 'ok', 1), await d.click(reply.message_id, 'ok', 2)
    await d.delay_updates()
    view.buttons['ok'].label = '1'
    first, first_gate = await d.held(one.response.edit_message(view=view))
    view.buttons['ok'].label = '2'
    second, second_gate = await d.held(two.response.edit_message(view=view))
    first_gate.set()
    await first
    await d.update_arrives()
    assert view.buttons['ok'].label == '2'
    second_gate.set()
    await second


@on_fake_clock
async def test_a_new_reply_does_not_untrack_the_clicked_message(d):
    d.leave_out_message_ids()
    view = Clicks('ok')
    message = await d.send(view)
    interaction = await d.click(message.id, 'ok')
    await interaction.response.defer(thinking=True)
    reply = await interaction.edit_original_response(view=Clicks('other'))
    assert reply.id != message.id
    await d.disable(message.id)
    assert view.buttons['ok'].disabled


@on_fake_clock
async def test_a_webhook_without_a_client_can_remove_a_view(d):
    d.rest.webhook(1, 'token', CHANNEL, application_id=str(APP))
    async with aiohttp.ClientSession() as session:
        webhook = discord.Webhook.partial(1, 'token', session=session)
        view = discord.ui.View()
        view.add_item(discord.ui.Button(label='link', url='https://example.com'))
        message = await webhook.send('menu', view=view, wait=True)
        assert message.components
        edited = await webhook.edit_message(message.id, view=None)
    assert edited.components == []
