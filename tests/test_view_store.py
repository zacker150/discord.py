"""Which view answers a click, which modal a submission, and how they end.

Each section but the last has the name of a bug in specs/view-store/README.md, and so have its tests. They fail without
the bug's fix. The last section shows behavior that must stay.
"""

from __future__ import annotations

import asyncio

import discord
import pytest

from fake_views import Clicks, Counter, Form, copy, in_a_thread, on_fake_clock, settle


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
