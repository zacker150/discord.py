"""Behavior that looks like a bug, or a known gap, shown against the real library. These tests pass today.

Run from the repository root: python -m pytest -q specs/view-store/repro/not_bugs.py
"""

import asyncio
import json
import os
import sys

import discord
import pytest

sys.path.insert(0, os.path.dirname(__file__))
from bugs import Counter, Form, command, outside_a_loop  # noqa: E402
from fake import Clicks, fake_discord, settle, until  # noqa: E402

pytestmark = pytest.mark.asyncio


def http_error():
    class Response:
        status = 500
        reason = 'Internal Server Error'

    return discord.DiscordServerError(Response(), 'down')


async def held(d, coro):
    """Starts a request that Discord applies but whose answer stays on the way until the gate is opened."""
    d.gate = gate = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(coro)
    await settle()
    return task, gate


async def test_a_click_before_the_answer_to_the_send_is_lost():
    async with fake_discord() as d:
        view = Clicks('ok')
        sending, gate = await held(d, d.channel.send(view=view))
        (message_id,) = d.messages
        d.click(message_id, 'ok')
        await settle()
        gate.set_result(None)
        await sending
        assert view.clicks == []
        d.click(message_id, 'ok')
        await settle()
        assert view.clicks == ['ok']


async def test_two_edits_at_once_answered_in_reverse_order():
    async with fake_discord() as d:
        one, two = Clicks('ok'), Clicks('ok')
        message = await d.channel.send(view=Clicks('ok'))
        first, first_gate = await held(d, message.edit(view=one))
        second, second_gate = await held(d, message.edit(view=two))
        second_gate.set_result(None)
        await second
        first_gate.set_result(None)
        await first
        d.click(message.id, 'ok')  # The message shows `two`.
        await settle()
        assert (one.clicks, two.clicks) == (['ok'], [])


@pytest.mark.parametrize('end', ['stop', 'timeout'])
async def test_a_view_that_ends_while_its_message_is_sent_is_not_stored(end):
    async with fake_discord() as d:
        view = Clicks('ok', timeout=0.05)
        first = await d.channel.send(view=view)
        editing, gate = await held(d, first.edit(view=view))
        view.stop() if end == 'stop' else await until(view.is_finished)
        gate.set_result(None)
        await editing
        assert view.is_finished()
        assert d.anything_stored() == {}


async def test_a_replaced_view_goes_on_until_it_times_out():
    async with fake_discord() as d:
        old = Clicks('ok', timeout=0.05)
        message = await d.channel.send(view=old)
        await message.edit(view=None)
        assert not old.is_finished()
        await until(lambda: old.timed_out)
        assert old.timed_out
        assert d.anything_stored() == {}


async def test_a_closed_modal_is_kept_until_it_times_out():
    async with fake_discord() as d:
        form = Form(timeout=0.05)
        await command(d, 1).response.send_modal(form)
        assert not form.is_finished()
        await until(form.is_finished)
        assert form.is_finished()
        assert d.anything_stored() == {}


async def test_a_removed_button_is_answered_until_the_edit_is_done_but_not_dispatched():
    async with fake_discord() as d:
        view = Clicks('a', 'b')
        message = await d.channel.send(view=view)
        view.remove_item(view.buttons['b'])
        d.click(message.id, 'b')
        await settle()
        assert view.clicks == []
        view.stop()
        assert d.anything_stored() == {}


async def test_a_dynamic_click_does_not_reach_the_view_it_was_sent_with():
    async with fake_discord() as d:
        Counter.clicks.clear()
        view = Clicks('ok', dynamic=[Counter(1)])
        message = await d.channel.send(view=view)
        d.click(message.id, 'counter:1')
        await settle()
        assert Counter.clicks == ['counter:1']
        assert view.clicks == []


async def test_dynamic_items_alone_on_a_message_work_after_the_view_ends():
    async with fake_discord() as d:
        Counter.clicks.clear()
        view = Clicks(dynamic=[Counter(1)])
        message = await d.channel.send(view=view)
        view.stop()
        d.click(message.id, 'counter:1')
        await settle()
        assert Counter.clicks == ['counter:1']
        assert list(d.anything_stored()) == ['dynamic']


async def test_a_view_no_longer_follows_updates_after_a_failed_edit():
    async with fake_discord() as d:
        view = Clicks('ok')
        message = await d.channel.send(view=view)
        d.fail = http_error()
        with pytest.raises(discord.DiscordServerError):
            await message.edit(view=Clicks('other'))
        payload = d.messages[message.id]
        payload['components'][0]['components'][0]['disabled'] = True
        d.message_update(payload)
        assert not view.buttons['ok'].disabled
        d.click(message.id, 'ok')
        await settle()
        assert view.clicks == ['ok']


async def test_a_view_with_only_links_does_not_time_out():
    async with fake_discord() as d:
        view = discord.ui.View(timeout=0.05)
        view.add_item(discord.ui.Button(label='link', url='https://example.com'))
        await d.channel.send(view=view)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(view.wait(), 0.3)


async def test_a_view_with_only_links_times_out_if_send_message_sent_it():
    async with fake_discord() as d:
        view = Clicks(timeout=0.05)
        view.add_item(discord.ui.Button(label='link', url='https://example.com'))
        await command(d, 1).response.send_message(view=view)
        assert await asyncio.wait_for(view.wait(), 1) is True


async def test_setting_the_timeout_to_zero_does_not_end_the_view():
    async with fake_discord() as d:
        view = Clicks('ok', timeout=None)
        await d.channel.send(view=view)
        view.timeout = 0
        await asyncio.sleep(0.1)
        assert not view.is_finished()


async def test_setting_the_timeout_in_a_thread_takes_effect_when_the_old_one_runs_out():
    async with fake_discord() as d:
        view = Clicks('ok', timeout=0.1)
        await d.channel.send(view=view)
        await settle()
        await outside_a_loop(lambda: setattr(view, 'timeout', 1))
        await asyncio.sleep(0.2)
        assert not view.is_finished()
        assert await asyncio.wait_for(view.wait(), 5) is True
        assert d.anything_stored() == {}


async def test_a_view_made_with_timeout_zero_does_not_time_out():
    async with fake_discord() as d:
        view = Clicks('ok', timeout=0)
        await d.channel.send(view=view)
        await asyncio.sleep(0.1)
        assert not view.is_finished()


async def test_one_modal_object_submitted_twice_at_once_mixes_the_text():
    """A modal keeps the submitted text on itself, so it's made for one submission."""

    class Slow(discord.ui.Modal, title='Slow'):
        text = discord.ui.TextInput(label='text', custom_id='text')
        seen = []

        async def interaction_check(self, interaction):
            await settle()
            return True

        async def on_submit(self, interaction):
            self.seen.append((interaction.user.id, self.text.value))

    async with fake_discord() as d:
        modal = Slow(custom_id='slow')
        d.client.add_view(modal)
        for user_id in (1, 2):
            row = {'type': 1, 'components': [{'type': 4, 'custom_id': 'text', 'value': f'from {user_id}'}]}
            data = {'custom_id': 'slow', 'components': [row]}
            d.state.parse_interaction_create(d.interaction(5, data, user_id=user_id))
        await settle()
        await settle()
        assert modal.seen == [(1, 'from 2'), (2, 'from 2')]


async def test_a_modal_made_at_import_time_can_be_sent_and_submitted_any_number_of_times():
    async with fake_discord() as d:
        form = await outside_a_loop(Form)
        for user_id in (1, 2, 1, 3):
            await command(d, user_id).response.send_modal(form)
            d.submit('form', user_id=user_id)
            await settle()
        assert form.submitted_by == [1, 2, 1, 3]
        assert d.anything_stored() == {}


async def test_an_import_time_modal_that_is_sent_again_answers_all_users_who_have_it_open():
    async with fake_discord() as d:
        form = await outside_a_loop(Form)
        for user_id in (1, 2):
            await command(d, user_id).response.send_modal(form)
        d.submit('form', user_id=1)
        await settle()
        await command(d, 3).response.send_modal(form)
        d.submit('form', user_id=2)
        await settle()
        await command(d, 4).response.send_modal(form)
        d.submit('form', user_id=3)
        await settle()
        assert form.submitted_by == [1, 2, 3]


async def test_a_submission_of_an_import_time_modal_ends_it_until_it_is_sent_again():
    async with fake_discord() as d:
        form = await outside_a_loop(Form)
        for user_id in (1, 2):
            await command(d, user_id).response.send_modal(form)
        for user_id in (1, 2):
            d.submit('form', user_id=user_id)
            await settle()
        assert form.submitted_by == [1]


async def test_an_import_time_modal_may_end_while_it_is_sent_to_another_user():
    async with fake_discord() as d:
        form = await outside_a_loop(Form)
        await command(d, 1).response.send_modal(form)
        sending, gate = await held(d, command(d, 2).response.send_modal(form))
        d.submit('form', user_id=1)
        await settle()
        gate.set_result(None)
        await sending
        d.submit('form', user_id=2)
        await settle()
        assert form.submitted_by == [1, 2]


async def test_an_import_time_modal_can_be_added_again():
    """An app may call add_view in on_ready, which runs again after a reconnect."""
    async with fake_discord() as d:
        form = await outside_a_loop(Form)
        for user_id in (1, 2):
            d.client.add_view(form)
            d.submit('form', user_id=user_id)
            await settle()
        assert form.submitted_by == [1, 2]


async def test_overlapping_edits_of_a_reply_to_a_command():
    """Two users click at almost the same time. Each click relabels the button and edits the message."""
    async with fake_discord() as d:
        view = Clicks('ok')
        id = (await command(d, 1).response.send_message(view=view)).message_id
        click = {'custom_id': 'ok', 'component_type': 2}
        one, two = (d.as_object(d.interaction(3, click, id, user_id=u)) for u in (1, 2))
        view.buttons['ok'].label = '1'
        first, first_gate = await held(d, one.response.edit_message(view=view))
        update = json.loads(json.dumps(d.messages[id]))
        view.buttons['ok'].label = '2'
        second, second_gate = await held(d, two.response.edit_message(view=view))
        first_gate.set_result(None)
        await first
        d.message_update(update, interaction={'id': '5', 'type': 2, 'name': 'x', 'user': update['author']})
        assert view.buttons['ok'].label == '2'
        second_gate.set_result(None)
        await second


async def test_a_new_reply_does_not_untrack_the_clicked_message():
    async with fake_discord() as d:
        view = Clicks('ok')
        message = await d.channel.send(view=view)
        interaction = d.as_object(d.interaction(3, {'custom_id': 'ok', 'component_type': 2}, message.id))
        await interaction.response.defer(thinking=True)
        d.responding_to = None
        reply = await interaction.edit_original_response(view=Clicks('other'))
        assert reply.id != message.id
        payload = d.messages[message.id]
        payload['components'][0]['components'][0]['disabled'] = True
        d.message_update(payload)
        assert view.buttons['ok'].disabled


async def test_a_webhook_without_a_client_can_remove_a_view():
    async with fake_discord() as d:
        message = await d.channel.send(view=Clicks('ok'))
        d.responding_to = message.id
        webhook = discord.Webhook.partial(1, 'token', session=object())
        edited = await webhook.edit_message(message.id, view=None)
        assert edited.components == []
