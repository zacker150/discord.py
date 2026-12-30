"""User code that calls back into its view at awkward moments. These tests must pass with and without the fixes.

Run from the repository root: python -m pytest -q specs/view-store/repro/callbacks.py
"""

import asyncio
import gc
import json
import os
import sys
import weakref

import discord
import pytest

sys.path.insert(0, os.path.dirname(__file__))
from bugs import Counter, Form, command, outside_a_loop  # noqa: E402
from fake import Clicks, fake_discord, settle, until  # noqa: E402

pytestmark = pytest.mark.asyncio


class Reacts(Clicks):
    """Runs the given function at one of the places where the library calls user code."""

    def __init__(self, place, act, **kwargs):
        super().__init__('ok', **kwargs)
        self.place, self.act = place, act
        self.message = None
        self.done = 0

    async def react(self, place):
        if place == self.place:
            await self.act(self)
            self.done += 1

    def recorder(self, custom_id):
        async def callback(interaction):
            self.clicks.append(custom_id)
            if self.place == 'on_error':
                raise RuntimeError('from the callback')
            await self.react('callback')

        return callback

    async def interaction_check(self, interaction):
        await self.react('interaction_check')
        return True

    async def on_error(self, interaction, error, item):
        assert str(error) == 'from the callback', repr(error)
        await self.react('on_error')

    async def on_timeout(self):
        self.timed_out = True
        await self.react('on_timeout')


async def stop(view):
    view.stop()


async def edit(view):
    await view.message.edit(view=view)


async def send(view):
    await view.message.channel.send(view=view)


async def add_and_edit(view):
    view.add_item(discord.ui.Button(label='more', custom_id='more'))
    await view.message.edit(view=view)


async def remove_and_edit(view):
    view.remove_item(view.buttons['ok'])
    view.add_item(discord.ui.Button(label='more', custom_id='more'))
    await view.message.edit(view=view)


async def clear_edit_and_stop(view):
    view.clear_items()
    await view.message.edit(view=view)
    view.stop()


async def new_timeout(view):
    view.timeout = 0.05


ACTS = [stop, edit, send, add_and_edit, remove_and_edit, clear_edit_and_stop, new_timeout]


@pytest.mark.parametrize('act', ACTS)
@pytest.mark.parametrize('place', ['callback', 'interaction_check', 'on_error', 'on_timeout'])
async def test_a_view_that_acts_on_itself_leaves_nothing_behind(place, act):
    async with fake_discord() as d:
        view = Reacts(place, act, timeout=0.05 if place == 'on_timeout' else 60)
        view.message = await d.channel.send(view=view)
        if place == 'on_timeout':
            await until(lambda: view.done)
        else:
            d.click(view.message.id, 'ok')
            await settle()
            await settle()
        assert view.done == 1
        if act is new_timeout and place != 'on_timeout':
            assert not view.is_finished()
        view.stop()
        assert view.is_finished()
        assert await asyncio.wait_for(view.wait(), 5) is (place == 'on_timeout')
        if act is not send:  # On two messages: see OneMessageRemembered.
            assert d.anything_stored() == {}


async def test_an_overridden_stop_runs_once_and_ends_the_view():
    class Counts(Clicks):
        stops = 0

        def stop(self):
            self.stops += 1
            super().stop()

    async with fake_discord() as d:
        view = Counts('ok', timeout=60)
        await d.channel.send(view=view)
        waiter = asyncio.create_task(view.wait())
        await settle()
        view.stop()
        assert await asyncio.wait_for(waiter, 5) is False
        assert view.stops == 1
        assert d.anything_stored() == {}


@pytest.mark.parametrize('end', ['stop', 'timeout'])
async def test_an_ended_view_can_be_collected(end):
    async with fake_discord() as d:
        d.client.add_dynamic_items(Counter)
        view = Clicks('ok', timeout=0.05, dynamic=[Counter(1)])
        message = await d.channel.send(view=view)
        await message.edit(view=Clicks('ok', timeout=None))
        waiter = asyncio.create_task(view.wait())
        await settle()
        if end == 'stop':
            view.stop()
        await asyncio.wait_for(waiter, 5)
        gone = weakref.ref(view)
        del view, waiter, message
        await settle()
        gc.collect()
        assert gone() is None


@pytest.mark.parametrize('made', ['in the loop', 'in a thread'])
async def test_an_ended_modal_can_be_collected(made):
    async with fake_discord() as d:
        form = Form() if made == 'in the loop' else await outside_a_loop(Form)
        await command(d, 1).response.send_modal(form)
        d.submit('form', user_id=1)
        await settle()
        gone = weakref.ref(form)
        del form
        await settle()
        gc.collect()
        assert gone() is None


async def test_one_modal_object_sent_to_two_users_answers_the_first():
    async with fake_discord() as d:
        form = Form()
        await command(d, 1).response.send_modal(form)
        await command(d, 2).response.send_modal(form)
        d.submit('form', user_id=1)
        await settle()
        d.submit('form', user_id=2)
        await settle()
        assert form.submitted_by == [1]
        assert d.anything_stored() == {}


async def test_a_modal_added_for_everyone_answers_a_user_without_an_own_one():
    async with fake_discord() as d:
        form = Form()
        d.client.add_view(form)
        d.submit('form', user_id=7)
        await settle()
        assert form.submitted_by == [7]
        assert d.anything_stored() == {}


async def test_a_form_can_be_submitted_again_after_an_error():
    class Fails(Form):
        async def on_submit(self, interaction):
            await super().on_submit(interaction)
            if len(self.submitted_by) == 1:
                raise RuntimeError('first')

        async def on_error(self, interaction, error):
            pass

    async with fake_discord() as d:
        form = Fails()
        await command(d, 1).response.send_modal(form)
        for _ in range(2):
            d.submit('form', user_id=1)
            await settle()
        assert form.submitted_by == [1, 1]
        assert form.is_finished()


async def test_removed_dynamic_items_stay_removed():
    async with fake_discord() as d:
        Counter.clicks.clear()
        d.client.add_dynamic_items(Counter)
        view = Clicks('ok', dynamic=[Counter(1)])
        message = await d.channel.send(view=view)
        d.client.remove_dynamic_items(Counter)
        d.click(message.id, 'counter:1')
        view.stop()
        d.click(message.id, 'counter:1')
        await settle()
        assert Counter.clicks == []
        assert d.anything_stored() == {}


async def test_a_button_that_moved_to_an_ended_view_is_not_run():
    async with fake_discord() as d:
        first, second = Clicks('ok'), Clicks()
        message = await d.channel.send(view=first)
        button = first.buttons['ok']
        first.remove_item(button)
        second.add_item(button)
        second.stop()
        d.click(message.id, 'ok')
        await settle()
        assert first.clicks == []


@pytest.mark.parametrize('error', [None, 'refused', 'cancelled'])
async def test_nothing_of_an_edit_stays_behind(error):
    async with fake_discord() as d:
        view = Clicks('ok')
        message = await d.channel.send(view=view)
        if error == 'refused':
            d.fail = RuntimeError('refused')
            with pytest.raises(RuntimeError):
                await message.edit(view=view)
        elif error == 'cancelled':
            d.gate = asyncio.get_running_loop().create_future()
            task = asyncio.create_task(message.edit(view=view))
            await settle()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        await message.edit(view=view)
        payload = d.messages[message.id]
        payload['components'][0]['components'][0]['disabled'] = True
        d.message_update(payload)
        assert view.buttons['ok'].disabled
        view.stop()
        assert d.anything_stored() == {}


async def test_a_class_can_be_used_again_after_it_was_removed():
    async with fake_discord() as d:
        d.client.add_dynamic_items(Counter)
        d.client.remove_dynamic_items(Counter)
        view = Clicks('ok', dynamic=[Counter(1)])
        await d.channel.send(view=view)
        assert 'dynamic' in d.anything_stored()
        view.stop()
        assert d.anything_stored() == {}


@pytest.mark.parametrize('drop', [False, True])
async def test_a_class_leaves_after_edits_of_its_message(drop):
    async with fake_discord() as d:
        view = Clicks('ok', dynamic=[Counter(1)])
        message = await d.channel.send(view=view)
        await message.edit(view=view)
        if drop:
            view.remove_item(view.children[1])
            await message.edit(view=view)
            assert 'dynamic' not in d.anything_stored()
        view.stop()
        assert d.anything_stored() == {}


async def test_the_timeout_does_not_start_before_the_view_is_sent():
    async with fake_discord():
        view = Clicks('ok')
        view.timeout = 0.05
        await asyncio.sleep(0.2)
        assert not view.is_finished()


async def test_the_library_keeps_a_modal_that_only_a_user_has_open():
    submitted = []

    class Kept(Form):
        async def on_submit(self, interaction):
            submitted.append(interaction.user.id)

    async with fake_discord() as d:
        await command(d, 1).response.send_modal(Kept())
        gc.collect()
        d.submit('form', user_id=1)
        await settle()
        assert submitted == [1]


async def test_a_modal_made_in_the_loop_ends_for_good():
    async with fake_discord() as d:
        form = Form()
        for _ in range(2):
            await command(d, 1).response.send_modal(form)
            d.submit('form', user_id=1)
            await settle()
        assert form.submitted_by == [1]
        assert form.is_finished()
        with pytest.raises(ValueError):
            d.client.add_view(form)


@pytest.mark.parametrize('made', ['in the loop', 'at import time'])
async def test_a_modal_added_for_everyone_ends_with_its_first_submission(made):
    async with fake_discord() as d:
        form = Form() if made == 'in the loop' else await outside_a_loop(Form)
        d.client.add_view(form)
        for user_id in (7, 8):
            d.submit('form', user_id=user_id)
            await settle()
        assert form.submitted_by == [7]


def edit_by(route, d, message, **changes):
    """Edits a message that was sent before, as a handler of a click on it could do."""
    if route == 'Message.edit':
        return message.edit(**changes)
    if route == 'PartialMessage.edit':
        return d.channel.get_partial_message(message.id).edit(**changes)
    interaction = d.as_object(d.interaction(3, {'custom_id': 'ok', 'component_type': 2}, message.id))
    if route == 'response.edit_message':
        return interaction.response.edit_message(**changes)
    if route == 'followup.edit_message':
        return interaction.followup.edit_message(message.id, **changes)
    interaction.response._response_type = discord.InteractionResponseType.deferred_message_update
    return interaction.edit_original_response(**changes)


ROUTES = ['Message.edit', 'PartialMessage.edit', 'response.edit_message']
UNGUARDED_ROUTES = ['followup.edit_message', 'edit_original_response']  # See test_UnguardedEdit.


@pytest.mark.parametrize('route', ROUTES)
async def test_an_earlier_update_during_an_edit_is_ignored(route):
    async with fake_discord() as d:
        view = Clicks('ok')
        message = await d.channel.send(view=view)
        earlier = json.loads(json.dumps(d.messages[message.id]))
        view.buttons['ok'].label = 'new'
        d.gate = gate = asyncio.get_running_loop().create_future()
        edit = asyncio.create_task(edit_by(route, d, message, view=view))
        await settle()
        d.message_update(earlier)
        assert view.buttons['ok'].label == 'new'
        gate.set_result(None)
        await edit


@pytest.mark.parametrize('route', ROUTES + UNGUARDED_ROUTES)
async def test_an_edit_without_a_view_keeps_the_view_tracked(route):
    async with fake_discord() as d:
        view = Clicks('ok')
        message = await d.channel.send(view=view)
        await edit_by(route, d, message, content='text')
        payload = d.messages[message.id]
        payload['components'][0]['components'][0]['disabled'] = True
        d.message_update(payload)
        assert view.buttons['ok'].disabled
