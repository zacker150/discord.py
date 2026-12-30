"""User code that calls back into its view or modal at awkward moments."""

from __future__ import annotations

import asyncio
import gc
import weakref

import discord
import pytest

from fake_views import Clicks, Counter, Form, copy, in_a_thread, on_fake_clock, settle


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
    view.timeout = 5


ACTS = [stop, edit, send, add_and_edit, remove_and_edit, clear_edit_and_stop, new_timeout]


@pytest.mark.parametrize('act', ACTS)
@pytest.mark.parametrize('place', ['callback', 'interaction_check', 'on_error', 'on_timeout'])
@on_fake_clock
async def test_a_view_that_acts_on_itself_leaves_nothing_behind(d, place, act):
    view = Reacts(place, act, timeout=10 if place == 'on_timeout' else 60)
    view.message = await d.channel.send(view=view)
    if place == 'on_timeout':
        await asyncio.sleep(11)
    else:
        d.click(view.message.id, 'ok')
        await settle()
        await settle()
    assert view.done == 1
    if act is new_timeout and place != 'on_timeout':
        assert not view.is_finished()
    view.stop()
    assert view.is_finished()
    assert await view.wait() is (place == 'on_timeout')
    assert d.anything_stored() == {}


@on_fake_clock
async def test_an_overridden_stop_runs_once_and_ends_the_view(d):
    class Counts(Clicks):
        stops = 0

        def stop(self):
            self.stops += 1
            super().stop()

    view = Counts('ok', timeout=60)
    await d.channel.send(view=view)
    waiter = asyncio.create_task(view.wait())
    await settle()
    view.stop()
    assert await waiter is False
    assert view.stops == 1
    assert d.anything_stored() == {}


@pytest.mark.parametrize('end', ['stop', 'timeout'])
@on_fake_clock
async def test_an_ended_view_can_be_collected(d, end):
    d.client.add_dynamic_items(Counter)
    view = Clicks('ok', timeout=10, dynamic=[Counter(1)])
    message = await d.channel.send(view=view)
    await message.edit(view=Clicks('ok', timeout=None))
    waiter = asyncio.create_task(view.wait())
    await settle()
    if end == 'stop':
        view.stop()
    await waiter
    gone = weakref.ref(view)
    del view, waiter, message
    await settle()
    gc.collect()
    assert gone() is None


@pytest.mark.parametrize('made', ['in the loop', 'in a thread'])
@on_fake_clock
async def test_an_ended_modal_can_be_collected(d, made):
    form = Form() if made == 'in the loop' else in_a_thread(Form)
    await d.command(1).response.send_modal(form)
    d.submit('form', user_id=1)
    await settle()
    gone = weakref.ref(form)
    del form
    await settle()
    gc.collect()
    assert gone() is None


@on_fake_clock
async def test_one_modal_object_sent_to_two_users_answers_the_first(d):
    form = Form()
    await d.command(1).response.send_modal(form)
    await d.command(2).response.send_modal(form)
    d.submit('form', user_id=1)
    await settle()
    d.submit('form', user_id=2)
    await settle()
    assert form.submitted_by == [1]
    assert d.anything_stored() == {}


@on_fake_clock
async def test_a_modal_added_for_everyone_answers_a_user_without_an_own_one(d):
    form = Form()
    d.client.add_view(form)
    d.submit('form', user_id=7)
    await settle()
    assert form.submitted_by == [7]
    assert d.anything_stored() == {}


@on_fake_clock
async def test_a_form_can_be_submitted_again_after_an_error(d):
    class Fails(Form):
        async def on_submit(self, interaction):
            await super().on_submit(interaction)
            if len(self.submitted_by) == 1:
                raise RuntimeError('first')

        async def on_error(self, interaction, error):
            pass

    form = Fails()
    await d.command(1).response.send_modal(form)
    for _ in range(2):
        d.submit('form', user_id=1)
        await settle()
    assert form.submitted_by == [1, 1]
    assert form.is_finished()


@on_fake_clock
async def test_removed_dynamic_items_stay_removed(d):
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


@on_fake_clock
async def test_a_button_that_moved_to_an_ended_view_is_not_run(d):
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
@on_fake_clock
async def test_nothing_of_an_edit_stays_behind(d, error):
    view = Clicks('ok')
    message = await d.channel.send(view=view)
    if error == 'refused':
        d.fail = RuntimeError('refused')
        with pytest.raises(RuntimeError):
            await message.edit(view=view)
    elif error == 'cancelled':
        task, _ = await d.held(message.edit(view=view))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await message.edit(view=view)
    d.disable(message.id)
    assert view.buttons['ok'].disabled
    view.stop()
    assert d.anything_stored() == {}


@on_fake_clock
async def test_a_class_can_be_used_again_after_it_was_removed(d):
    d.client.add_dynamic_items(Counter)
    d.client.remove_dynamic_items(Counter)
    view = Clicks('ok', dynamic=[Counter(1)])
    await d.channel.send(view=view)
    assert '_dynamic_items' in d.anything_stored()
    view.stop()
    assert d.anything_stored() == {}


@pytest.mark.parametrize('drop', [False, True])
@on_fake_clock
async def test_a_class_leaves_after_edits_of_its_message(d, drop):
    view = Clicks('ok', dynamic=[Counter(1)])
    message = await d.channel.send(view=view)
    await message.edit(view=view)
    if drop:
        view.remove_item(view.children[1])
        await message.edit(view=view)
        assert '_dynamic_items' not in d.anything_stored()
    view.stop()
    assert d.anything_stored() == {}


@on_fake_clock
async def test_the_timeout_does_not_start_before_the_view_is_sent(d):
    view = Clicks('ok')
    view.timeout = 5
    await asyncio.sleep(100)
    assert not view.is_finished()


@on_fake_clock
async def test_a_modal_made_in_the_loop_ends_for_good(d):
    form = Form()
    for _ in range(2):
        await d.command(1).response.send_modal(form)
        d.submit('form', user_id=1)
        await settle()
    assert form.submitted_by == [1]
    assert form.is_finished()
    with pytest.raises(ValueError):
        d.client.add_view(form)


@pytest.mark.parametrize('made', ['in the loop', 'at import time'])
@on_fake_clock
async def test_a_modal_added_for_everyone_ends_with_its_first_submission(d, made):
    form = Form() if made == 'in the loop' else in_a_thread(Form)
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
    interaction = d.clicked(message.id, 'ok')
    if route == 'response.edit_message':
        return interaction.response.edit_message(**changes)
    if route == 'followup.edit_message':
        return interaction.followup.edit_message(message.id, **changes)
    interaction.response._response_type = discord.InteractionResponseType.deferred_message_update
    return interaction.edit_original_response(**changes)


ROUTES = ['Message.edit', 'PartialMessage.edit', 'response.edit_message', 'followup.edit_message', 'edit_original_response']


@pytest.mark.parametrize('route', ROUTES[:3])
@on_fake_clock
async def test_an_earlier_update_during_an_edit_is_ignored(d, route):
    view = Clicks('ok')
    message = await d.channel.send(view=view)
    earlier = copy(d.messages[message.id])
    view.buttons['ok'].label = 'new'
    edit, gate = await d.held(edit_by(route, d, message, view=view))
    d.message_update(earlier)
    assert view.buttons['ok'].label == 'new'
    gate.set_result(None)
    await edit


@pytest.mark.parametrize('route', ROUTES)
@on_fake_clock
async def test_an_edit_without_a_view_keeps_the_view_tracked(d, route):
    view = Clicks('ok')
    message = await d.channel.send(view=view)
    await edit_by(route, d, message, content='text')
    d.disable(message.id)
    assert view.buttons['ok'].disabled
