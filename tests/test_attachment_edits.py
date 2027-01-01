"""add_files and remove_attachments keep what earlier edits of the same message did. See specs/cached-edits."""

from __future__ import annotations

import asyncio
import io

import discord
import pytest

from fake_views import CHANNEL, on_fake_clock
from fakes.http import FakeSession, FakeSyncSession, Fault, Rest


def upload(name):
    return discord.File(io.BytesIO(name.encode()), name)


def names(attachments):
    return [attachment.filename for attachment in attachments]


async def channel(d):
    return await d.channel.send('files', file=upload('a.txt'))


async def original(d):
    interaction = await d.command()
    await interaction.response.send_message('files', file=upload('a.txt'), ephemeral=True)
    return await interaction.original_response()


async def callback(d):
    interaction = await d.command()
    response = await interaction.response.send_message('files', file=upload('a.txt'))
    return response.resource


async def followup(d):
    interaction = await d.command()
    await interaction.response.defer()
    await interaction.followup.send('first')
    return await interaction.followup.send('files', file=upload('a.txt'), ephemeral=True, wait=True)


async def in_thread(d):
    """Discord finds it only with the ID of its thread."""
    d.rest.webhook(1, 'hook', channel=CHANNEL)
    d.rest.threads['777'] = dict(parent_id=str(CHANNEL), name='thread', archived=False)
    hook = discord.Webhook.partial(1, 'hook', session=FakeSession(d.rest))
    return await hook.send('files', file=upload('a.txt'), wait=True, thread=discord.Object(777))


async def webhook(d):
    d.rest.webhook(1, 'hook', channel=CHANNEL)
    hook = discord.Webhook.partial(1, 'hook', session=FakeSession(d.rest))
    return await hook.send('files', file=upload('a.txt'), wait=True)


KINDS = [channel, original, callback, followup, webhook, in_thread]


def at_discord(d, message):
    messages = d.messages if str(message.id) in d.messages else d.rest.messages
    return [attachment['filename'] for attachment in messages[str(message.id)]['attachments']]


@pytest.mark.parametrize('kind', KINDS)
@on_fake_clock
async def test_edits_in_a_row_add_up(d, kind):
    message = await kind(d)
    await message.add_files(upload('b.txt'))
    edited = await message.add_files(upload('c.txt'), upload('d.txt'))
    assert type(edited) is type(message)
    assert names(edited.attachments) == at_discord(d, message) == ['a.txt', 'b.txt', 'c.txt', 'd.txt']
    await message.remove_attachments(edited.attachments[1])
    await message.remove_attachments(edited.attachments[3])
    assert at_discord(d, message) == ['a.txt', 'c.txt']


@pytest.mark.parametrize('kind', KINDS)
@on_fake_clock
async def test_edits_at_the_same_time_add_up(d, kind):
    message = await kind(d)
    edits = [message.add_files(upload('b.txt')), message.add_files(upload('c.txt'))]
    edits.append(message.remove_attachments(message.attachments[0]))
    await asyncio.gather(*edits)
    assert at_discord(d, message) == ['b.txt', 'c.txt']


@on_fake_clock
async def test_sent_and_cached_message_are_the_same_to_discord(d):
    """The cached message is another object than the one that send() returned. An edit of one shows in the other later."""
    sent = await channel(d)
    await d.seen()
    await d.delay_updates()
    cached = d.state._get_message(sent.id)
    assert cached is not sent
    await asyncio.gather(sent.add_files(upload('b.txt')), cached.add_files(upload('c.txt')))
    assert at_discord(d, sent) == ['a.txt', 'b.txt', 'c.txt']
    await d.updates_arrive()
    assert names(cached.attachments) == ['a.txt', 'b.txt', 'c.txt']


@on_fake_clock
async def test_bot_that_may_not_read_messages_can_still_add_files(d):
    """A message of its own can be edited without the permission to read the history."""
    message = await channel(d)
    refused = (403, {}, {'code': 50013, 'message': 'Missing Permissions'})
    d.rest.plans.append(Fault(refused, only=('GET', '/channels/.*')))
    await message.add_files(upload('b.txt'))
    assert at_discord(d, message) == ['a.txt', 'b.txt']


@on_fake_clock
async def test_failed_read_changes_nothing(d):
    message = await channel(d)
    d.rest.plans.append(Fault((404, {}, {'code': 10008, 'message': 'Unknown Message'}), only=('GET', '/channels/.*')))
    with pytest.raises(discord.NotFound):
        await message.add_files(upload('b.txt'))
    assert at_discord(d, message) == ['a.txt']


@on_fake_clock
async def test_original_response_is_fetched_once(d):
    interaction = await d.command()
    await interaction.response.send_message('files')
    message = await interaction.original_response()
    assert await interaction.original_response() is message


@pytest.mark.parametrize('where', [{}, {'thread': discord.Object(777)}], ids=['channel', 'thread'])
def test_edits_of_a_sync_webhook_in_a_row_add_up(where):
    pytest.importorskip('requests')
    rest = Rest()
    rest.webhook(1, 'hook')
    rest.threads['777'] = dict(parent_id='2', name='thread', archived=False)
    with FakeSyncSession(rest) as session:
        hook = discord.SyncWebhook.partial(1, 'hook', session=session)
        message = hook.send('files', file=upload('a.txt'), wait=True, **where)
        message.add_files(upload('b.txt'))
        edited = message.add_files(upload('c.txt'))
        assert names(edited.attachments) == ['a.txt', 'b.txt', 'c.txt']
        assert names(message.remove_attachments(edited.attachments[1]).attachments) == ['a.txt', 'c.txt']
    rest.assert_clean()
