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
from fake import Clicks, fake_discord, settle  # noqa: E402

pytestmark = pytest.mark.asyncio


def http_error():
    class Response:
        status = 500
        reason = 'Internal Server Error'

    return discord.DiscordServerError(Response(), 'down')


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
        await asyncio.sleep(0.2)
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


async def test_DynamicOnlyNeverEnds():
    async with fake_discord() as d:
        view = Clicks(dynamic=[Counter(1)])
        message = await d.channel.send(view=view)
        view.stop()
        d.click(message.id, 'counter:1')
        await settle()
        assert Counter.clicks == []
        assert d.anything_stored() == {}


async def test_FailedEditUntracks():
    async with fake_discord() as d:
        view = Clicks('ok')
        message = await d.channel.send(view=view)
        d.fail = http_error()
        with pytest.raises(discord.DiscordServerError):
            await message.edit(view=Clicks('other'))
        payload = d.messages[message.id]
        payload['components'][0]['components'][0]['disabled'] = True
        d.message_update(payload)
        assert view.buttons['ok'].disabled


async def test_UnguardedEdit():
    """The update of an earlier edit must not overwrite the view while a later edit is being sent."""
    async with fake_discord() as d:
        view = Clicks('ok')
        message = await d.channel.send(view=view)
        interaction = d.as_object(d.interaction(3, {'custom_id': 'ok', 'component_type': 2}, message.id))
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
        await asyncio.sleep(0.3)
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
        assert await two is False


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
        await asyncio.sleep(0.2)
        assert view.timed_out
        assert d.anything_stored() == {}


async def test_MadeOutsideLoop_stop_then_wait():
    async with fake_discord() as d:
        view = await outside_a_loop(lambda: Clicks('ok'))
        await d.channel.send(view=view)
        view.stop()
        assert view.is_finished()
        assert await asyncio.wait_for(view.wait(), 1) is False


async def test_TimeoutChange_shorter():
    async with fake_discord() as d:
        view = Clicks('ok', timeout=60)
        await d.channel.send(view=view)
        await settle()
        view.timeout = 0.05
        await asyncio.sleep(0.3)
        assert view.timed_out


async def test_TimeoutChange_from_none():
    async with fake_discord() as d:
        view = Clicks('ok', timeout=None)
        await d.channel.send(view=view)
        view.timeout = 0.05
        await asyncio.sleep(0.3)
        assert view.timed_out


async def test_TimeoutChange_none_and_back():
    async with fake_discord() as d:
        view = Clicks('ok', timeout=0.05)
        await d.channel.send(view=view)
        await settle()
        view.timeout = None
        await asyncio.sleep(0.1)
        view.timeout = 0.05
        await asyncio.sleep(0.3)
        assert view.timed_out


async def test_LinkOnlyNeverEnds():
    async with fake_discord() as d:
        view = discord.ui.View(timeout=0.05)
        view.add_item(discord.ui.Button(label='link', url='https://example.com'))
        await d.channel.send(view=view)
        assert await asyncio.wait_for(view.wait(), 1) is True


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
        await asyncio.sleep(0.2)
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
