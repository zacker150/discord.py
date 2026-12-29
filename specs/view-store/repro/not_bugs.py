"""Behavior that looks like a bug, or a known gap, shown against the real library. These tests pass today.

Run from the repository root: python -m pytest -q specs/view-store/repro/not_bugs.py
"""

import asyncio
import os
import sys

import discord
import pytest

sys.path.insert(0, os.path.dirname(__file__))
from bugs import Counter, Form, command  # noqa: E402
from fake import Clicks, fake_discord, settle  # noqa: E402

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
        view.stop() if end == 'stop' else await asyncio.sleep(0.2)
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
        await asyncio.sleep(0.2)
        assert old.timed_out
        assert d.anything_stored() == {}


async def test_a_closed_modal_is_kept_until_it_times_out():
    async with fake_discord() as d:
        form = Form(timeout=0.05)
        await command(d, 1).response.send_modal(form)
        assert not form.is_finished()
        await asyncio.sleep(0.2)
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
