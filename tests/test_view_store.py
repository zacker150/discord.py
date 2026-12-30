"""Which view answers a click, which modal a submission, and how they end.

Most sections have the names of the bugs in specs/view-store/README.md, and so have their tests. These fail without the
bug's fix. The sections about a mistake that a fix could make come right after that fix. The last one shows behavior that
must stay.
"""

from __future__ import annotations

import asyncio
import gc
import threading
import weakref

import discord
import pytest

from fake_views import Clicks, Counter, FakeDiscord, Form, copy, in_a_thread, on_fake_clock, settle, user


# CancelledWait


@on_fake_clock
async def test_cancelled_wait_clicks_still_work(d):
    view = Clicks('ok')
    message = await d.channel.send(view=view)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(view.wait(), 1)
    d.click(message.id, 'ok')
    await settle()
    assert view.clicks == ['ok']


@on_fake_clock
async def test_cancelled_wait_the_view_still_times_out(d):
    view = Clicks('ok', timeout=10)
    await d.channel.send(view=view)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(view.wait(), 1)
    await asyncio.sleep(10)
    assert view.timed_out
    assert d.anything_stored() == {}


@on_fake_clock
async def test_cancelled_wait_other_tasks_go_on_waiting(d):
    view = Clicks('ok')
    await d.channel.send(view=view)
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
    message = await d.channel.send(view=view)
    d.click(message.id, 'ok')
    await settle()
    assert view.clicks == ['ok']


@on_fake_clock
async def test_made_outside_loop_it_times_out(d):
    view = in_a_thread(lambda: Clicks('ok', timeout=10))
    await d.channel.send(view=view)
    await asyncio.sleep(11)
    assert view.timed_out
    assert d.anything_stored() == {}


@on_fake_clock
async def test_made_outside_loop_wait_after_stop_returns(d):
    view = in_a_thread(lambda: Clicks('ok'))
    await d.channel.send(view=view)
    view.stop()
    assert view.is_finished()
    assert await asyncio.wait_for(view.wait(), 1) is False


@on_fake_clock
async def test_made_outside_loop_wait_after_the_submission_of_a_modal_returns(d):
    form = in_a_thread(Form)
    await d.command().response.send_modal(form)
    d.submit('form')
    await settle()
    assert await asyncio.wait_for(form.wait(), 1) is False


@on_fake_clock
async def test_made_outside_loop_wait_after_each_send_of_a_modal(d):
    """FORM = Form() at import time. Every command sends it and waits for the submission."""
    form = in_a_thread(Form)
    for user_id in (1, 2, 1):
        await d.command(user_id).response.send_modal(form)
        waiter = asyncio.create_task(form.wait())
        await settle()
        assert not waiter.done()
        d.submit('form', user_id)
        await settle()
        assert waiter.done() and waiter.result() is False
    assert form.submitted_by == [1, 2, 1]


@on_fake_clock
async def test_made_outside_loop_several_users_have_one_modal_and_each_command_waits(d):
    form = in_a_thread(Form)

    async def send(user_id):
        await d.command(user_id).response.send_modal(form)
        waiter = asyncio.create_task(form.wait())
        await settle()
        return waiter

    waiters = [await send(1), await send(2)]
    d.submit('form', 1)
    await settle()
    assert [w.done() for w in waiters] == [True, True]  # nobody can tell whose submission it was
    third = await send(3)
    d.submit('form', 2)
    await settle()
    assert third.done()
    await send(4)
    d.submit('form', 3)
    await settle()
    assert form.submitted_by == [1, 2, 3]


@on_fake_clock
async def test_made_outside_loop_a_modal_times_out_after_each_send(d):
    form = in_a_thread(lambda: Form(timeout=10))
    for times in (1, 2):
        await d.command().response.send_modal(form)
        assert not form.is_finished()
        assert await asyncio.wait_for(form.wait(), 11) is True
        await settle()
        assert form.timeouts == times
        assert d.anything_stored() == {}


@on_fake_clock
async def test_made_outside_loop_a_submission_after_the_timeout_is_dropped_until_the_modal_is_sent_again(d):
    form = in_a_thread(lambda: Form(timeout=10))
    await d.command(1).response.send_modal(form)
    await asyncio.sleep(11)
    d.submit('form', 1)
    await settle()
    assert form.submitted_by == []
    await d.command(2).response.send_modal(form)
    d.submit('form', 1)
    await settle()
    assert form.submitted_by == [1]


# EndTakesOthers


@pytest.mark.parametrize('end', ['stop', 'timeout'])
@on_fake_clock
async def test_end_takes_others_clicks_reach_the_newer_view(d, end):
    old, new = Clicks('ok', timeout=10), Clicks('ok')
    message = await d.channel.send(view=old)
    await message.edit(view=new)
    if end == 'stop':
        old.stop()
    await asyncio.sleep(11)
    assert old.timed_out is (end == 'timeout')
    d.click(message.id, 'ok')
    await settle()
    assert new.clicks == ['ok']


@on_fake_clock
async def test_end_takes_others_the_newer_view_follows_its_message(d):
    old, new = Clicks('a'), Clicks('b')
    message = await d.channel.send(view=old)
    await message.edit(view=new)
    old.stop()
    d.disable(message.id)
    assert new.buttons['b'].disabled


@on_fake_clock
async def test_end_takes_others_a_newer_persistent_view_stays(d):
    old, new = Clicks('ok'), Clicks('ok')
    message = d.message_from_before_a_restart('ok')
    d.client.add_view(old)
    d.client.add_view(new)
    old.stop()
    d.click(message, 'ok')
    await settle()
    assert new.clicks == ['ok']


@on_fake_clock
async def test_end_takes_others_a_form_that_was_opened_twice(d):
    """A user opens a form, closes it, and opens it again. The first one times out."""
    old, new = Form(timeout=10), Form()
    await d.command().response.send_modal(old)
    await d.command().response.send_modal(new)
    await asyncio.sleep(11)
    assert old.timeouts == 1
    d.submit('form')
    await settle()
    assert new.submitted_by == [1]


# ModalCrossUser


@pytest.mark.parametrize('made', ['in the loop', 'at import time'])
@on_fake_clock
async def test_modal_cross_user_each_user_has_an_own_form(d, made):
    """Two modals with one custom_id. Those made at import time could be a form in two languages."""
    one, two = (Form() if made == 'in the loop' else in_a_thread(Form) for _ in range(2))
    await d.command(1).response.send_modal(one)
    await d.command(2).response.send_modal(two)
    for user_id in (1, 2):
        d.submit('form', user_id)
        await settle()
    assert (one.submitted_by, two.submitted_by) == ([1], [2])


@pytest.mark.parametrize('made', ['in the loop', 'at import time'])
@on_fake_clock
async def test_modal_cross_user_a_late_form_does_not_reach_the_form_of_another_user(d, made):
    one, two = Form(timeout=10), Form() if made == 'in the loop' else in_a_thread(Form)
    await d.command(1).response.send_modal(one)
    await asyncio.sleep(11)
    assert one.is_finished()
    await d.command(2).response.send_modal(two)
    d.submit('form', 1)
    await settle()
    assert two.submitted_by == []


@on_fake_clock
async def test_modal_cross_user_a_modal_for_everyone_stays_after_a_form_of_one_user(d):
    everyone, own = Form(), Form()
    d.client.add_view(everyone)
    await d.command(1).response.send_modal(own)
    d.submit('form', 1)
    await settle()
    d.submit('form', 2)
    await settle()
    assert (own.submitted_by, everyone.submitted_by) == ([1], [2])


@on_fake_clock
async def test_modal_cross_user_a_modal_for_everyone_answers_the_same_user_later(d):
    """The user submits their own form, and then one that was open on another device since before a restart."""
    everyone, own = Form(), Form()
    d.client.add_view(everyone)
    await d.command().response.send_modal(own)
    for _ in range(2):
        d.submit('form')
        await settle()
    assert (own.submitted_by, everyone.submitted_by) == ([1], [1])


# KeptModals. The library keeps a modal as long as a submission can reach it.


@on_fake_clock
async def test_kept_modals_a_modal_that_only_a_user_has_open(d):
    submitted = []

    class Kept(Form):
        async def on_submit(self, interaction):
            submitted.append(interaction.user.id)

    await d.command().response.send_modal(Kept())
    gc.collect()
    d.submit('form')
    await settle()
    assert submitted == [1]


@on_fake_clock
async def test_kept_modals_modals_with_an_id_of_their_own(d):
    """`id` is an attribute of the library, but a subclass may use the name too."""
    submitted = []

    class EditRecord(discord.ui.Modal, title='Edit'):
        def __init__(self, record_id):
            super().__init__()
            self.id = record_id

        async def on_submit(self, interaction):
            submitted.append(interaction.user.id)

    custom_ids = []
    for user_id in (1, 2):
        modal = EditRecord(42)
        custom_ids.append(modal.custom_id)
        await d.command(user_id).response.send_modal(modal)
        del modal
    gc.collect()
    for user_id, custom_id in zip((1, 2), custom_ids):
        d.submit(custom_id, user_id)
        await settle()
    assert submitted == [1, 2]
    assert d.anything_stored() == {}


@on_fake_clock
async def test_kept_modals_a_closed_form_goes_when_the_user_gets_another_one(d):
    forms = []
    for _ in range(3):
        form = Form()
        await d.command().response.send_modal(form)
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
        await d.command().response.send_modal(Ends(timeout=timeout))
    gc.collect()
    await asyncio.sleep(21)
    assert ended == [10, 20]
    assert d.anything_stored() == {}


@pytest.mark.parametrize('other_way', ['sent to another user', 'added for everyone'])
@on_fake_clock
async def test_kept_modals_a_form_that_can_be_reached_in_another_way_stays(d, other_way):
    submitted = []

    class Shared(Form):
        async def on_submit(self, interaction):
            submitted.append(interaction.user.id)

    form = Shared()
    await d.command(1).response.send_modal(form)
    if other_way == 'added for everyone':
        d.client.add_view(form)
    else:
        await d.command(2).response.send_modal(form)
    del form
    own = Form()
    await d.command(1).response.send_modal(own)
    gc.collect()
    d.submit('form', 2)
    await settle()
    assert submitted == [2]


@on_fake_clock
async def test_kept_modals_a_form_that_was_let_go_can_be_sent_again(d):
    submitted = []

    class Again(Form):
        async def on_submit(self, interaction):
            submitted.append(interaction.user.id)

    form = Again()
    await d.command(1).response.send_modal(form)
    await d.command(1).response.send_modal(Form())
    await d.command(2).response.send_modal(form)
    del form
    gc.collect()
    d.submit('form', 2)
    await settle()
    assert submitted == [2]


# OneMessageRemembered


@on_fake_clock
async def test_one_message_remembered_nothing_stays_after_the_end(d):
    view = Clicks('ok')
    for _ in range(3):
        await d.channel.send(view=view)
    view.stop()
    assert d.anything_stored() == {}


@on_fake_clock
async def test_one_message_remembered_nothing_stays_of_a_removed_button(d):
    view = Clicks('a', 'b')
    first = await d.channel.send(view=view)
    second = await d.channel.send(view=view)
    view.remove_item(view.buttons['b'])
    await first.edit(view=view)
    await second.edit(view=view)
    view.stop()
    assert d.anything_stored() == {}


@on_fake_clock
async def test_one_message_remembered_a_persistent_view_takes_over_all_messages(d):
    view, persistent = Clicks('ok'), Clicks('ok')
    d.client.add_view(persistent)
    first = await d.channel.send(view=view)
    await d.channel.send(view=view)
    view.stop()
    d.click(first.id, 'ok')
    await settle()
    assert persistent.clicks == ['ok']


# SharedDynamic


@on_fake_clock
async def test_shared_dynamic_a_registered_class_stays_for_another_view(d):
    d.client.add_dynamic_items(Counter)
    message = await d.channel.send(view=Clicks(dynamic=[Counter(1)]))
    other = Clicks('ok', dynamic=[Counter(2)])
    await d.channel.send(view=other)
    other.stop()
    d.click(message.id, 'counter:1')
    await settle()
    assert Counter.clicks == ['counter:1']


@on_fake_clock
async def test_shared_dynamic_a_registered_class_stays_without_a_view(d):
    old_view = Clicks('ok', dynamic=[Counter(1)])
    old = await d.channel.send(view=old_view)
    old_view.stop()
    d.client.add_dynamic_items(Counter)
    other = Clicks('ok', dynamic=[Counter(2)])
    await d.channel.send(view=other)
    other.stop()
    d.click(old.id, 'counter:1')
    await settle()
    assert Counter.clicks == ['counter:1']


@on_fake_clock
async def test_shared_dynamic_a_class_leaves_with_its_last_view(d):
    one, two = Clicks('ok', dynamic=[Counter(1)]), Clicks('ok', dynamic=[Counter(2)])
    await d.channel.send(view=one)
    await d.channel.send(view=two)
    one.stop()
    assert '_dynamic_items' in d.anything_stored()
    two.stop()
    assert d.anything_stored() == {}


@pytest.mark.parametrize('how', ['stop', 'edit'])
@on_fake_clock
async def test_shared_dynamic_the_other_view_keeps_its_dynamic_button(d, how):
    one, two = Clicks('ok', dynamic=[Counter(1)]), Clicks('ok', dynamic=[Counter(2)])
    message = await d.channel.send(view=one)
    other = await d.channel.send(view=two)
    if how == 'stop':
        two.stop()
    else:
        two.remove_item(two.children[1])
        await other.edit(view=two)
    d.click(message.id, 'counter:1')
    await settle()
    assert Counter.clicks == ['counter:1']


# TimeoutChange


@on_fake_clock
async def test_timeout_change_zero_means_no_timeout(d):
    """As in View(timeout=0)."""
    view = Clicks('ok', timeout=10)
    await d.channel.send(view=view)
    view.timeout = 0
    await asyncio.sleep(100)
    assert not view.is_finished()


@on_fake_clock
async def test_timeout_change_shorter(d):
    view = Clicks('ok', timeout=60)
    await d.channel.send(view=view)
    await asyncio.sleep(5)
    view.timeout = 10
    await asyncio.sleep(9)
    assert not view.is_finished()
    await asyncio.sleep(2)
    assert view.timed_out


@on_fake_clock
async def test_timeout_change_from_none(d):
    view = Clicks('ok', timeout=None)
    await d.channel.send(view=view)
    view.timeout = 10
    await asyncio.sleep(11)
    assert view.timed_out


@on_fake_clock
async def test_timeout_change_to_none_and_back(d):
    view = Clicks('ok', timeout=10)
    await d.channel.send(view=view)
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
        other = FakeDiscord()
        other.client.add_view(view)
        return other

    started = in_a_thread(module)
    await started.client._async_setup_hook()
    view.timeout = 10
    await asyncio.sleep(11)
    assert view.timed_out
    assert started.anything_stored() == {}


# TimeoutFromAnotherThread. `view.timeout = x` can't restart the timer there. The new timeout counts when the old one runs out.


@on_fake_clock
async def test_timeout_from_another_thread_thread_without_an_event_loop(d):
    view = Clicks('ok', timeout=10)
    await d.channel.send(view=view)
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
    if client == 'only HTTP':
        d = FakeDiscord()  # it was never started, so it doesn't know its event loop
    ran_in = []

    class Here(Clicks):
        async def on_timeout(self):
            ran_in.append(threading.current_thread())

    view = Here('ok', timeout=10)
    await d.channel.send(view=view)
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
    assert d.anything_stored() == {}


@on_fake_clock
async def test_timeout_from_another_thread_view_without_a_timeout(d):
    """No timer runs, so there is nothing that could notice the new timeout."""
    view = Clicks('ok', timeout=None)
    await d.channel.send(view=view)

    async def shorten():
        view.timeout = 5

    in_a_thread(lambda: asyncio.run(shorten()))
    await asyncio.sleep(11)
    assert not view.is_finished()


@on_fake_clock
async def test_timeout_from_another_thread_view_that_was_added_before_the_client_ran(d):
    view = Clicks('ok')
    started = in_a_thread(FakeDiscord)
    in_a_thread(lambda: started.client.add_view(view))
    await started.client._async_setup_hook()

    async def shorten():
        view.timeout = 5
        assert asyncio.all_tasks() == {asyncio.current_task()}  # no timer in this loop
        return True

    assert in_a_thread(lambda: asyncio.run(shorten()))
    message = started.message_from_before_a_restart('ok')
    started.click(message, 'ok')
    await settle()
    assert view.clicks == ['ok']
    view.timeout = 10  # in the client's loop, so the timer starts
    await asyncio.sleep(11)
    assert view.timed_out


# UnguardedEdit


@pytest.mark.parametrize('route', ['edit_original_response', 'followup'])
@on_fake_clock
async def test_unguarded_edit_the_view_that_is_replaced_keeps_its_labels(d, route):
    """Two pages of a menu, whose buttons have the same custom_id. The gateway is faster than the answer."""
    one, two = Clicks('next'), Clicks('next')
    one.buttons['next'].label, two.buttons['next'].label = 'to page 2', 'to page 1'
    message = await d.channel.send(view=one)
    interaction = d.clicked(message.id, 'next')
    await interaction.response.defer()
    if route == 'followup':
        edit, gate = await d.held(interaction.followup.edit_message(message.id, view=two))
    else:
        edit, gate = await d.held(interaction.edit_original_response(view=two))
    d.message_update(d.messages[message.id])
    gate.set_result(None)
    await edit
    assert one.buttons['next'].label == 'to page 2'


async def update_during(d, view, message_id, make_edit):
    """What the button says if the update of an earlier edit arrives while a new label is on its way."""
    d.responding_to = message_id
    earlier = copy(d.messages[message_id])
    view.buttons['ok'].label = 'new'
    edit, gate = await d.held(make_edit())
    d.message_update(earlier)
    label = view.buttons['ok'].label
    gate.set_result(None)
    await edit
    return label


@on_fake_clock
async def test_unguarded_edit_edit_after_a_deferred_click(d):
    view = Clicks('ok')
    message = await d.channel.send(view=view)
    interaction = d.clicked(message.id)
    await interaction.response.defer()
    edit = lambda: interaction.edit_original_response(view=view)  # noqa: E731
    assert await update_during(d, view, message.id, edit) == 'new'
    assert await update_during(d, view, message.id, edit) == 'new'


@on_fake_clock
async def test_unguarded_edit_edit_of_a_reply_to_a_click(d):
    """Only the answer to `send_message` names the message."""
    view = Clicks('ok')
    other = await d.channel.send(view=Clicks('open'))
    interaction = d.clicked(other.id, 'open')
    reply = await interaction.response.send_message(view=view)
    edit = lambda: interaction.edit_original_response(view=view)  # noqa: E731
    assert await update_during(d, view, reply.message_id, edit) == 'new'


@on_fake_clock
async def test_unguarded_edit_second_edit_after_a_deferred_command(d):
    """Only the answer to the first edit names the message."""
    view = Clicks('ok')
    interaction = d.command()
    await interaction.response.defer()
    reply = await interaction.edit_original_response(view=view)
    edit = lambda: interaction.edit_original_response(view=view)  # noqa: E731
    assert await update_during(d, view, reply.id, edit) == 'new'


@on_fake_clock
async def test_unguarded_edit_edit_of_a_webhook_message(d):
    """Such as `interaction.followup.send` returns."""
    view = Clicks('ok')
    message = await d.channel.send(view=view)
    interaction = d.clicked(message.id)
    edit = lambda: interaction.followup.edit_message(message.id, view=view)  # noqa: E731
    assert await update_during(d, view, message.id, edit) == 'new'


# OverlappingEdits


@on_fake_clock
async def test_overlapping_edits_update_of_the_first_edit_during_the_second(d):
    view = Clicks('ok')
    message = await d.channel.send(view=view)
    view.buttons['ok'].label = '1'
    first, first_gate = await d.held(message.edit(view=view))
    update = copy(d.messages[message.id])
    view.buttons['ok'].label = '2'
    second, second_gate = await d.held(message.edit(view=view))
    first_gate.set_result(None)
    await first
    d.message_update(update)
    assert view.buttons['ok'].label == '2'
    second_gate.set_result(None)
    await second
    d.disable(message.id)
    assert view.buttons['ok'].disabled  # it follows its message again


# CommandReplyUntracked


@on_fake_clock
async def test_command_reply_untracked_a_view_in_a_reply_follows_its_message(d):
    """Discord's updates of a reply to a command have a field `interaction`."""
    view = Clicks('ok')
    reply = await d.command().response.send_message(view=view)
    d.disable(reply.message_id, interaction={'id': '5', 'type': 2, 'name': 'x', 'user': user(1)})
    assert view.buttons['ok'].disabled


# Known limits, and behavior that looks like a bug


def http_error():
    class Response:
        status = 500
        reason = 'Internal Server Error'

    return discord.DiscordServerError(Response(), 'down')


@on_fake_clock
async def test_a_click_before_the_answer_to_the_send_is_lost(d):
    view = Clicks('ok')
    sending, gate = await d.held(d.channel.send(view=view))
    (message_id,) = d.messages
    d.click(message_id, 'ok')
    await settle()
    gate.set_result(None)
    await sending
    assert view.clicks == []
    d.click(message_id, 'ok')
    await settle()
    assert view.clicks == ['ok']


@on_fake_clock
async def test_two_edits_at_once_answered_in_reverse_order(d):
    one, two = Clicks('ok'), Clicks('ok')
    message = await d.channel.send(view=Clicks('ok'))
    first, first_gate = await d.held(message.edit(view=one))
    second, second_gate = await d.held(message.edit(view=two))
    second_gate.set_result(None)
    await second
    first_gate.set_result(None)
    await first
    d.click(message.id, 'ok')  # The message shows `two`.
    await settle()
    assert (one.clicks, two.clicks) == (['ok'], [])


@pytest.mark.parametrize('end', ['stop', 'timeout'])
@on_fake_clock
async def test_a_view_that_ends_while_its_message_is_sent_is_not_stored(d, end):
    view = Clicks('ok', timeout=10)
    first = await d.channel.send(view=view)
    editing, gate = await d.held(first.edit(view=view))
    view.stop() if end == 'stop' else await asyncio.sleep(11)
    gate.set_result(None)
    await editing
    assert view.is_finished()
    assert d.anything_stored() == {}


@on_fake_clock
async def test_a_replaced_view_goes_on_until_it_times_out(d):
    old = Clicks('ok', timeout=10)
    message = await d.channel.send(view=old)
    await message.edit(view=None)
    assert not old.is_finished()
    await asyncio.sleep(11)
    assert old.timed_out
    assert d.anything_stored() == {}


@on_fake_clock
async def test_a_closed_modal_is_kept_until_it_times_out(d):
    form = Form(timeout=10)
    await d.command(1).response.send_modal(form)
    assert not form.is_finished()
    await asyncio.sleep(11)
    assert form.is_finished()
    assert d.anything_stored() == {}


@on_fake_clock
async def test_a_removed_button_is_answered_until_the_edit_is_done_but_not_dispatched(d):
    view = Clicks('a', 'b')
    message = await d.channel.send(view=view)
    view.remove_item(view.buttons['b'])
    d.click(message.id, 'b')
    await settle()
    assert view.clicks == []
    view.stop()
    assert d.anything_stored() == {}


@on_fake_clock
async def test_a_dynamic_click_does_not_reach_the_view_it_was_sent_with(d):
    view = Clicks('ok', dynamic=[Counter(1)])
    message = await d.channel.send(view=view)
    d.click(message.id, 'counter:1')
    await settle()
    assert Counter.clicks == ['counter:1']
    assert view.clicks == []


@on_fake_clock
async def test_dynamic_items_alone_on_a_message_work_after_the_view_ends(d):
    view = Clicks(dynamic=[Counter(1)])
    message = await d.channel.send(view=view)
    view.stop()
    d.click(message.id, 'counter:1')
    await settle()
    assert Counter.clicks == ['counter:1']
    assert set(d.anything_stored()) <= {'_dynamic_items', '_dynamic_item_uses'}


@on_fake_clock
async def test_a_view_no_longer_follows_updates_after_a_failed_edit(d):
    view = Clicks('ok')
    message = await d.channel.send(view=view)
    d.fail = http_error()
    with pytest.raises(discord.DiscordServerError):
        await message.edit(view=Clicks('other'))
    d.disable(message.id)
    assert not view.buttons['ok'].disabled
    d.click(message.id, 'ok')
    await settle()
    assert view.clicks == ['ok']


@on_fake_clock
async def test_a_view_with_only_links_does_not_time_out(d):
    view = discord.ui.View(timeout=10)
    view.add_item(discord.ui.Button(label='link', url='https://example.com'))
    await d.channel.send(view=view)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(view.wait(), 100)


@on_fake_clock
async def test_a_view_with_only_links_times_out_if_send_message_sent_it(d):
    view = Clicks(timeout=10)
    view.add_item(discord.ui.Button(label='link', url='https://example.com'))
    await d.command(1).response.send_message(view=view)
    assert await asyncio.wait_for(view.wait(), 11) is True


@on_fake_clock
async def test_setting_the_timeout_to_zero_does_not_end_the_view(d):
    view = Clicks('ok', timeout=None)
    await d.channel.send(view=view)
    view.timeout = 0
    await asyncio.sleep(100)
    assert not view.is_finished()


@on_fake_clock
async def test_a_view_made_with_timeout_zero_does_not_time_out(d):
    view = Clicks('ok', timeout=0)
    await d.channel.send(view=view)
    await asyncio.sleep(100)
    assert not view.is_finished()


@on_fake_clock
async def test_one_modal_object_submitted_twice_at_once_mixes_the_text(d):
    """A modal keeps the submitted text on itself, so it's made for one submission."""

    class Slow(discord.ui.Modal, title='Slow'):
        text = discord.ui.TextInput(label='text', custom_id='text')
        seen = []

        async def interaction_check(self, interaction):
            await settle()
            return True

        async def on_submit(self, interaction):
            self.seen.append((interaction.user.id, self.text.value))

    modal = Slow(custom_id='slow')
    d.client.add_view(modal)
    for user_id in (1, 2):
        row = {'type': 1, 'components': [{'type': 4, 'custom_id': 'text', 'value': f'from {user_id}'}]}
        data = {'custom_id': 'slow', 'components': [row]}
        d.state.parse_interaction_create(d.interaction(5, data, user_id=user_id))
    await settle()
    await settle()
    assert modal.seen == [(1, 'from 2'), (2, 'from 2')]


@on_fake_clock
async def test_a_modal_made_at_import_time_can_be_sent_and_submitted_any_number_of_times(d):
    form = in_a_thread(Form)
    for user_id in (1, 2, 1, 3):
        await d.command(user_id).response.send_modal(form)
        d.submit('form', user_id=user_id)
        await settle()
    assert form.submitted_by == [1, 2, 1, 3]
    assert d.anything_stored() == {}


@on_fake_clock
async def test_an_import_time_modal_that_is_sent_again_answers_all_users_who_have_it_open(d):
    form = in_a_thread(Form)
    for user_id in (1, 2):
        await d.command(user_id).response.send_modal(form)
    d.submit('form', user_id=1)
    await settle()
    await d.command(3).response.send_modal(form)
    d.submit('form', user_id=2)
    await settle()
    await d.command(4).response.send_modal(form)
    d.submit('form', user_id=3)
    await settle()
    assert form.submitted_by == [1, 2, 3]


@on_fake_clock
async def test_a_submission_of_an_import_time_modal_ends_it_until_it_is_sent_again(d):
    form = in_a_thread(Form)
    for user_id in (1, 2):
        await d.command(user_id).response.send_modal(form)
    for user_id in (1, 2):
        d.submit('form', user_id=user_id)
        await settle()
    assert form.submitted_by == [1]


@on_fake_clock
async def test_an_import_time_modal_may_end_while_it_is_sent_to_another_user(d):
    form = in_a_thread(Form)
    await d.command(1).response.send_modal(form)
    sending, gate = await d.held(d.command(2).response.send_modal(form))
    d.submit('form', user_id=1)
    await settle()
    gate.set_result(None)
    await sending
    d.submit('form', user_id=2)
    await settle()
    assert form.submitted_by == [1, 2]


@on_fake_clock
async def test_an_import_time_modal_can_be_added_again(d):
    """An app may call add_view in on_ready, which runs again after a reconnect."""
    form = in_a_thread(Form)
    for user_id in (1, 2):
        d.client.add_view(form)
        d.submit('form', user_id=user_id)
        await settle()
    assert form.submitted_by == [1, 2]


@on_fake_clock
async def test_overlapping_edits_of_a_reply_to_a_command(d):
    """Two users click at almost the same time. Each click relabels the button and edits the message."""
    view = Clicks('ok')
    id = (await d.command(1).response.send_message(view=view)).message_id
    one, two = d.clicked(id, user_id=1), d.clicked(id, user_id=2)
    view.buttons['ok'].label = '1'
    first, first_gate = await d.held(one.response.edit_message(view=view))
    update = copy(d.messages[id])
    view.buttons['ok'].label = '2'
    second, second_gate = await d.held(two.response.edit_message(view=view))
    first_gate.set_result(None)
    await first
    d.message_update(update, interaction={'id': '5', 'type': 2, 'name': 'x', 'user': update['author']})
    assert view.buttons['ok'].label == '2'
    second_gate.set_result(None)
    await second


@on_fake_clock
async def test_a_new_reply_does_not_untrack_the_clicked_message(d):
    view = Clicks('ok')
    message = await d.channel.send(view=view)
    interaction = d.clicked(message.id, 'ok')
    await interaction.response.defer(thinking=True)
    d.responding_to = None
    reply = await interaction.edit_original_response(view=Clicks('other'))
    assert reply.id != message.id
    d.disable(message.id)
    assert view.buttons['ok'].disabled


@on_fake_clock
async def test_a_webhook_without_a_client_can_remove_a_view(d):
    message = await d.channel.send(view=Clicks('ok'))
    d.responding_to = message.id
    webhook = discord.Webhook.partial(1, 'token', session=object())
    edited = await webhook.edit_message(message.id, view=None)
    assert edited.components == []
