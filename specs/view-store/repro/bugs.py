"""One test per bug, against the real library. Each test states the right behavior, so it fails until the bug is fixed.

Run from the repository root: python -m pytest -q specs/view-store/repro/bugs.py
"""

import asyncio
import json
import os
import sys

import discord
import pytest

sys.path.insert(0, os.path.dirname(__file__))
from fake import Clicks, fake_discord, settle, until  # noqa: E402

pytestmark = pytest.mark.asyncio


class Counter(discord.ui.DynamicItem[discord.ui.Button], template=r'counter:(?P<n>[0-9]+)'):
    clicks = []

    def __init__(self, n):
        super().__init__(discord.ui.Button(label=str(n), custom_id=f'counter:{n}'))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match['n']))

    async def callback(self, interaction):
        self.clicks.append(self.custom_id)


@pytest.fixture(autouse=True)
def no_clicks():
    Counter.clicks.clear()


async def test_EndTakesOthers_clicks():
    async with fake_discord() as d:
        old, new = Clicks('ok'), Clicks('ok')
        message = await d.channel.send(view=old)
        await message.edit(view=new)
        old.stop()
        d.click(message.id, 'ok')
        await settle()
        assert new.clicks == ['ok']


async def test_EndTakesOthers_clicks_when_the_old_view_times_out():
    async with fake_discord() as d:
        old, new = Clicks('ok', timeout=0.05), Clicks('ok')
        message = await d.channel.send(view=old)
        await message.edit(view=new)
        await until(old.is_finished)
        d.click(message.id, 'ok')
        await settle()
        assert new.clicks == ['ok']


async def test_EndTakesOthers_updates():
    async with fake_discord() as d:
        old, new = Clicks('a'), Clicks('b')
        message = await d.channel.send(view=old)
        await message.edit(view=new)
        old.stop()
        payload = d.messages[message.id]
        payload['components'][0]['components'][0]['disabled'] = True
        d.message_update(payload)
        assert new.buttons['b'].disabled


async def test_EndTakesOthers_persistent():
    async with fake_discord() as d:
        old, new = Clicks('ok'), Clicks('ok')
        message = await d.channel.send(view=Clicks('ok'))
        d.store._views.clear()  # The bot restarted.
        d.client.add_view(old)
        d.client.add_view(new)
        old.stop()
        d.click(message.id, 'ok')
        await settle()
        assert new.clicks == ['ok']


async def test_OneMessageRemembered():
    async with fake_discord() as d:
        view = Clicks('ok')
        for _ in range(3):
            await d.channel.send(view=view)
        view.stop()
        assert d.anything_stored() == {}


async def test_OneMessageRemembered_removed_item():
    async with fake_discord() as d:
        view = Clicks('a', 'b')
        first = await d.channel.send(view=view)
        second = await d.channel.send(view=view)
        view.remove_item(view.buttons['b'])
        await first.edit(view=view)
        await second.edit(view=view)
        view.stop()
        assert d.anything_stored() == {}


async def test_OneMessageRemembered_hides_a_persistent_view():
    async with fake_discord() as d:
        view, persistent = Clicks('ok'), Clicks('ok')
        d.client.add_view(persistent)
        first = await d.channel.send(view=view)
        await d.channel.send(view=view)
        view.stop()
        d.click(first.id, 'ok')
        await settle()
        assert persistent.clicks == ['ok']


async def test_SharedDynamic_registered_class():
    async with fake_discord() as d:
        d.client.add_dynamic_items(Counter)
        persistent = await d.channel.send(view=Clicks(dynamic=[Counter(1)]))
        other = Clicks('ok', dynamic=[Counter(2)])
        await d.channel.send(view=other)
        other.stop()
        d.click(persistent.id, 'counter:1')
        await settle()
        assert Counter.clicks == ['counter:1']


async def test_SharedDynamic_registered_class_without_a_view():
    """Only the registered class can answer the old message. Its view has ended."""
    async with fake_discord() as d:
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


async def test_SharedDynamic_class_leaves_with_its_last_view():
    async with fake_discord() as d:
        one, two = Clicks('ok', dynamic=[Counter(1)]), Clicks('ok', dynamic=[Counter(2)])
        await d.channel.send(view=one)
        await d.channel.send(view=two)
        one.stop()
        assert 'dynamic' in d.anything_stored()
        two.stop()
        assert d.anything_stored() == {}


async def test_SharedDynamic_two_views():
    async with fake_discord() as d:
        one, two = Clicks('ok', dynamic=[Counter(1)]), Clicks('ok', dynamic=[Counter(2)])
        message = await d.channel.send(view=one)
        await d.channel.send(view=two)
        two.stop()
        d.click(message.id, 'counter:1')
        await settle()
        assert Counter.clicks == ['counter:1']


async def test_SharedDynamic_removed_by_an_edit():
    async with fake_discord() as d:
        one, two = Clicks('ok', dynamic=[Counter(1)]), Clicks('ok', dynamic=[Counter(2)])
        message = await d.channel.send(view=one)
        other = await d.channel.send(view=two)
        two.remove_item(two.children[1])
        await other.edit(view=two)
        d.click(message.id, 'counter:1')
        await settle()
        assert Counter.clicks == ['counter:1']


@pytest.mark.parametrize('route', ['edit_original_response', 'followup'])
async def test_UnguardedEdit_writes_to_the_old_view(route):
    """Two pages of a menu, whose buttons have the same custom_ids. Showing page 2 relabels the button of page 1."""
    async with fake_discord() as d:
        one, two = Clicks('next'), Clicks('next')
        one.buttons['next'].label, two.buttons['next'].label = 'to page 2', 'to page 1'
        message = await d.channel.send(view=one)
        interaction = d.as_object(d.interaction(3, {'custom_id': 'next', 'component_type': 2}, message.id))
        await interaction.response.defer()
        d.gate = gate = asyncio.get_running_loop().create_future()
        if route == 'followup':
            edit = asyncio.create_task(interaction.followup.edit_message(message.id, view=two))
        else:
            edit = asyncio.create_task(interaction.edit_original_response(view=two))
        await settle()
        d.message_update(d.messages[message.id])  # The gateway is faster than the answer.
        gate.set_result(None)
        await edit
        assert one.buttons['next'].label == 'to page 2'


async def test_UnguardedEdit_later_edit_of_a_reply():
    """The same for a reply to a click, whose message only the answer to `send_message` names."""
    async with fake_discord() as d:
        view = Clicks('ok')
        other = await d.channel.send(view=Clicks('open'))
        interaction = d.as_object(d.interaction(3, {'custom_id': 'open', 'component_type': 2}, other.id))
        response = await interaction.response.send_message(view=view)
        d.responding_to = response.message_id
        earlier = json.loads(json.dumps(d.messages[response.message_id]))
        view.buttons['ok'].label = 'new'
        d.gate = gate = asyncio.get_running_loop().create_future()
        edit = asyncio.create_task(interaction.edit_original_response(view=view))
        await settle()
        d.message_update(earlier)
        label = view.buttons['ok'].label
        gate.set_result(None)
        await edit
        assert label == 'new'


async def test_UnguardedEdit_after_a_deferred_command():
    """Only the answer to the first edit names the message."""
    async with fake_discord() as d:
        view = Clicks('ok')
        interaction = d.as_object(d.interaction(2, {'id': '5', 'name': 'x', 'type': 1}))
        await interaction.response.defer()
        first = await interaction.edit_original_response(view=view)
        d.responding_to = first.id
        earlier = json.loads(json.dumps(d.messages[first.id]))
        view.buttons['ok'].label = 'new'
        d.gate = gate = asyncio.get_running_loop().create_future()
        edit = asyncio.create_task(interaction.edit_original_response(view=view))
        await settle()
        d.message_update(earlier)
        label = view.buttons['ok'].label
        gate.set_result(None)
        await edit
        assert label == 'new'


async def test_UnguardedEdit():
    """The update of an earlier edit must not overwrite the view while a later edit is being sent."""
    async with fake_discord() as d:
        view = Clicks('ok')
        message = await d.channel.send(view=view)
        interaction = d.as_object(d.interaction(3, {'custom_id': 'ok', 'component_type': 2}, message.id))
        await interaction.response.defer()
        await interaction.edit_original_response(view=view)
        earlier = json.loads(json.dumps(d.messages[message.id]))
        view.buttons['ok'].label = 'new'
        d.gate = gate = asyncio.get_running_loop().create_future()
        edit = asyncio.create_task(interaction.edit_original_response(view=view))
        await settle()
        d.message_update(earlier)
        label = view.buttons['ok'].label
        gate.set_result(None)
        await edit
        assert label == 'new'


async def test_UnguardedEdit_webhook():
    """The same, for a webhook message, such as `interaction.followup.send` returns."""
    async with fake_discord() as d:
        view = Clicks('ok')
        message = await d.channel.send(view=view)
        interaction = d.as_object(d.interaction(3, {'custom_id': 'ok', 'component_type': 2}, message.id))
        earlier = json.loads(json.dumps(d.messages[message.id]))
        view.buttons['ok'].label = 'new'
        d.gate = gate = asyncio.get_running_loop().create_future()
        edit = asyncio.create_task(interaction.followup.edit_message(message.id, view=view))
        await settle()
        d.message_update(earlier)
        label = view.buttons['ok'].label
        gate.set_result(None)
        await edit
        assert label == 'new'


async def test_OverlappingEdits():
    """The first edit's answer arrives while the second edit is being sent, and then the first edit's update."""
    async with fake_discord() as d:
        view = Clicks('ok')
        message = await d.channel.send(view=view)
        loop = asyncio.get_running_loop()
        view.buttons['ok'].label = '1'
        d.gate = first_gate = loop.create_future()
        first = asyncio.create_task(message.edit(view=view))
        await settle()
        update = json.loads(json.dumps(d.messages[message.id]))
        view.buttons['ok'].label = '2'
        d.gate = second_gate = loop.create_future()
        second = asyncio.create_task(message.edit(view=view))
        await settle()
        first_gate.set_result(None)
        await first
        d.message_update(update)
        label = view.buttons['ok'].label
        second_gate.set_result(None)
        await second
        assert label == '2'
        payload = d.messages[message.id]
        payload['components'][0]['components'][0]['disabled'] = True
        d.message_update(payload)
        assert view.buttons['ok'].disabled  # The view follows its message again.


async def test_CommandReplyUntracked():
    """Discord's updates for a reply to a command carry an `interaction` field."""
    async with fake_discord() as d:
        view = Clicks('ok')
        interaction = d.as_object(d.interaction(2, {'id': '5', 'name': 'x', 'type': 1}))
        response = await interaction.response.send_message(view=view)
        payload = d.messages[response.message_id]
        payload['components'][0]['components'][0]['disabled'] = True
        d.message_update(payload, interaction={'id': str(interaction.id), 'type': 2, 'name': 'x', 'user': payload['author']})
        assert view.buttons['ok'].disabled


async def test_CancelledWait_clicks():
    async with fake_discord() as d:
        view = Clicks('ok')
        message = await d.channel.send(view=view)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(view.wait(), 0.01)
        d.click(message.id, 'ok')
        await settle()
        assert view.clicks == ['ok']


async def test_CancelledWait_timeout():
    async with fake_discord() as d:
        view = Clicks('ok', timeout=0.1)
        await d.channel.send(view=view)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(view.wait(), 0.01)
        await until(lambda: view.timed_out)
        assert view.timed_out
        assert d.anything_stored() == {}


async def test_CancelledWait_other_waiter():
    async with fake_discord() as d:
        view = Clicks('ok')
        await d.channel.send(view=view)
        one, two = asyncio.create_task(view.wait()), asyncio.create_task(view.wait())
        await settle()
        one.cancel()
        await settle()
        assert not two.done()
        view.stop()
        assert await asyncio.wait_for(two, 5) is False


def outside_a_loop(make):
    """Runs `make` where no event loop is running, like module-level code."""
    return asyncio.get_running_loop().run_in_executor(None, make)


async def test_MadeOutsideLoop_clicks():
    async with fake_discord() as d:
        view = await outside_a_loop(lambda: Clicks('ok'))
        message = await d.channel.send(view=view)
        d.click(message.id, 'ok')
        await settle()
        assert view.clicks == ['ok']


async def test_MadeOutsideLoop_timeout():
    async with fake_discord() as d:
        view = await outside_a_loop(lambda: Clicks('ok', timeout=0.05))
        await d.channel.send(view=view)
        await until(lambda: view.timed_out)
        assert view.timed_out
        assert d.anything_stored() == {}


async def test_MadeOutsideLoop_stop_then_wait():
    async with fake_discord() as d:
        view = await outside_a_loop(lambda: Clicks('ok'))
        await d.channel.send(view=view)
        view.stop()
        assert view.is_finished()
        assert await asyncio.wait_for(view.wait(), 1) is False


async def test_MadeOutsideLoop_modal_wait_after_the_submission():
    async with fake_discord() as d:
        form = await outside_a_loop(Form)
        await command(d, 1).response.send_modal(form)
        d.submit('form', user_id=1)
        await settle()
        assert await asyncio.wait_for(form.wait(), 1) is False


async def test_MadeOutsideLoop_modal_wait_for_each_send():
    """FORM = Form() at import time. Every command sends it and waits for the submission."""
    async with fake_discord() as d:
        form = await outside_a_loop(Form)
        for user_id in (1, 2, 1):
            await command(d, user_id).response.send_modal(form)
            waiter = asyncio.create_task(form.wait())
            await settle()
            assert not waiter.done()
            d.submit('form', user_id=user_id)
            await settle()
            assert waiter.done() and waiter.result() is False
        assert form.submitted_by == [1, 2, 1]


async def test_MadeOutsideLoop_modal_with_several_users_who_wait():
    async with fake_discord() as d:
        form = await outside_a_loop(Form)

        async def send(user_id):
            await command(d, user_id).response.send_modal(form)
            waiter = asyncio.create_task(form.wait())
            await settle()
            return waiter

        waiters = [await send(1), await send(2)]
        d.submit('form', user_id=1)
        await settle()
        assert [w.done() for w in waiters] == [True, True]  # Nobody can tell whose submission it was.
        third = await send(3)
        d.submit('form', user_id=2)
        await settle()
        assert third.done()
        await send(4)
        d.submit('form', user_id=3)
        await settle()
        assert form.submitted_by == [1, 2, 3]


async def test_MadeOutsideLoop_modal_timeout():
    async with fake_discord() as d:
        form = await outside_a_loop(lambda: Form(timeout=0.05))
        for _ in range(2):
            await command(d, 1).response.send_modal(form)
            assert not form.is_finished()
            assert await asyncio.wait_for(form.wait(), 1) is True
            assert d.anything_stored() == {}


async def test_TimeoutChange_to_zero():
    """0 means no timeout, as in View(timeout=0)."""
    async with fake_discord() as d:
        view = Clicks('ok', timeout=0.05)
        await d.channel.send(view=view)
        await settle()
        view.timeout = 0
        await asyncio.sleep(0.2)
        assert not view.is_finished()


async def test_TimeoutChange_shorter():
    async with fake_discord() as d:
        view = Clicks('ok', timeout=60)
        await d.channel.send(view=view)
        await settle()
        view.timeout = 0.05
        await until(lambda: view.timed_out)
        assert view.timed_out


async def test_TimeoutChange_from_none():
    async with fake_discord() as d:
        view = Clicks('ok', timeout=None)
        await d.channel.send(view=view)
        view.timeout = 0.05
        await until(lambda: view.timed_out)
        assert view.timed_out


async def test_TimeoutChange_none_and_back():
    async with fake_discord() as d:
        view = Clicks('ok', timeout=0.05)
        await d.channel.send(view=view)
        await settle()
        view.timeout = None
        await asyncio.sleep(0.1)
        view.timeout = 0.05
        await until(lambda: view.timed_out)
        assert view.timed_out


class Form(discord.ui.Modal, title='Form'):
    def __init__(self, **kwargs):
        super().__init__(custom_id='form', **kwargs)
        self.submitted_by = []

    async def on_submit(self, interaction):
        self.submitted_by.append(interaction.user.id)


def command(d, user_id):
    return d.as_object(d.interaction(2, {'id': '5', 'name': 'x', 'type': 1}, user_id=user_id))


async def test_EndTakesOthers_modal():
    """A user opens a form, closes it, and opens it again. The first one times out."""
    async with fake_discord() as d:
        old, new = Form(timeout=0.05), Form()
        await command(d, 1).response.send_modal(old)
        await command(d, 1).response.send_modal(new)
        await until(old.is_finished)
        d.submit('form', user_id=1)
        await settle()
        assert new.submitted_by == [1]


async def test_ModalCrossUser():
    """Two users have the same form open."""
    async with fake_discord() as d:
        one, two = Form(), Form()
        await command(d, 1).response.send_modal(one)
        await command(d, 2).response.send_modal(two)
        d.submit('form', user_id=1)
        await settle()
        d.submit('form', user_id=2)
        await settle()
        assert (one.submitted_by, two.submitted_by) == ([1], [2])


async def test_ModalCrossUser_ended_form():
    """One user's form has timed out, another user has the same form open."""
    async with fake_discord() as d:
        one, two = Form(timeout=0.05), Form()
        await command(d, 1).response.send_modal(one)
        await until(one.is_finished)
        await command(d, 2).response.send_modal(two)
        d.submit('form', user_id=1)
        await settle()
        assert two.submitted_by == []


async def test_EndTakesOthers_persistent_modal():
    """A form sent to a user takes the place of the modal that was added for everyone."""
    async with fake_discord() as d:
        everyone, own = Form(), Form()
        d.client.add_view(everyone)
        await command(d, 1).response.send_modal(own)
        d.submit('form', user_id=1)
        await settle()
        d.submit('form', user_id=2)
        await settle()
        assert (own.submitted_by, everyone.submitted_by) == ([1], [2])


async def test_EndTakesOthers_persistent_modal_after_the_own_form():
    """The user has submitted their own form, and then an old one that was on another screen since before the restart."""
    async with fake_discord() as d:
        everyone, own = Form(), Form()
        d.client.add_view(everyone)
        await command(d, 1).response.send_modal(own)
        for _ in range(2):
            d.submit('form', user_id=1)
            await settle()
        assert (own.submitted_by, everyone.submitted_by) == ([1], [1])
