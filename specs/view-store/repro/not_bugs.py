"""Behavior that looks like a bug, or a known gap, shown against the real library. These tests pass today.

Run from the repository root: python -m pytest -q specs/view-store/repro/not_bugs.py
"""

import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from bugs import Counter, Form, command  # noqa: E402
from fake import Clicks, fake_discord, settle  # noqa: E402

pytestmark = pytest.mark.asyncio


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
