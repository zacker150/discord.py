"""The library reads some payloads more than once, so reading one must not change it."""

from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

import discord
from cached_edits_world import GUILD, MESSAGE, TEXT, World as MessageWorld
from discord.activity import create_activity
from discord.app_commands import Namespace
from fakes import payloads
from fakes.clock import fake_clock
from state_world import World

both_clients = pytest.mark.parametrize('shards', [None, 1])
HELLO = {'type': 4, 'state': 'hello', 'name': 'Custom Status'}
CUSTOM = {
    'text': discord.CustomActivity('hello'),
    'emoji': discord.CustomActivity('hello', emoji='👋'),
    'server emoji': discord.CustomActivity('hello', emoji=discord.PartialEmoji(name='wave', id=5, animated=True)),
    'only an emoji': discord.CustomActivity(None, emoji='👋'),
    'other name': discord.CustomActivity('hello', state='bye'),
}


# Activities

ACTIVITIES = {
    'custom': ({**HELLO, 'emoji': {'name': '👋'}, 'created_at': 5}, discord.CustomActivity),
    'custom without a name': ({'type': 4, 'state': 'hello'}, discord.Activity),
    'game': ({'type': 0, 'name': 'chess', 'timestamps': {'start': 1, 'end': 2}, 'assets': {}, 'created_at': 5}, discord.Game),
    'rich game': ({'type': 0, 'name': 'chess', 'application_id': '5', 'party': {'size': [1, 2]}}, discord.Activity),
    'stream': ({'type': 1, 'name': 'Twitch', 'url': 'https://twitch.tv/a', 'details': 'chess', 'state': 'x'}, discord.Streaming),
    'stream without a link': ({'type': 1, 'name': 'Twitch'}, discord.Activity),
    'Spotify': (
        {'type': 2, 'name': 'Spotify', 'sync_id': '1', 'session_id': '2', 'details': 'song', 'party': {'id': '3'}},
        discord.Spotify,
    ),
    'music': ({'type': 2, 'name': 'radio'}, discord.Activity),
    'unknown': ({'type': 77, 'name': 'x', 'emoji': {'name': '👋'}, 'buttons': ['a']}, discord.Activity),
}


@pytest.mark.parametrize('kind', ACTIVITIES)
def test_activity_is_read_twice(kind):
    data, cls = ACTIVITIES[kind]
    given = copy.deepcopy(data)
    first, second = create_activity(given, None), create_activity(given, None)
    assert given == data
    assert type(first) is type(second) is cls
    assert first.to_dict() == second.to_dict()


@both_clients
@pytest.mark.parametrize('kind', CUSTOM)
def test_activity_of_the_client(shards, kind):
    activity = CUSTOM[kind]
    options = dict(intents=discord.Intents.none(), activity=activity)
    client = discord.Client(**options) if shards is None else discord.AutoShardedClient(**options, shard_count=shards)
    for _ in range(3):
        assert client.activity == activity and type(client.activity) is discord.CustomActivity
    assert client._connection._activity == activity.to_dict()


def logins(w):
    """The activity of each login that reached Discord."""
    return [d['presence']['game'] for wire in w.server.wires for d in wire.conn.data(2)]


@both_clients
@pytest.mark.parametrize('again', ['new session', 'reopened'])
@pytest.mark.parametrize('before', [False, True])
@fake_clock
async def test_every_login_has_the_whole_activity(shards, again, before):
    """Somebody has read Client.activity before that, for example to log it, also before the first login."""
    async with World(1, shards=shards, activity=CUSTOM['text']) as w:
        await w.log_in()
        if before:
            assert str(w.client.activity) == 'hello'
        await (w.new_session() if again == 'new session' else w.reopen())
        await w.log_in()
        assert logins(w) == [HELLO] * 2
        assert w.wire().conn.session.presence['activities'] == [HELLO]


@both_clients
@fake_clock
async def test_activity_is_read_before_the_first_login(shards):
    w = World(1, shards=shards, activity=CUSTOM['text'])
    assert str(w.client.activity) == 'hello'
    async with w:
        await w.log_in()
        assert logins(w) == [HELLO]


@both_clients
@fake_clock
async def test_new_status_with_the_same_activity(shards):
    """A bot that changes only its status has to give the activity again."""
    async with World(1, shards=shards, activity=CUSTOM['text']) as w:
        await w.log_in()
        for status in (discord.Status.idle, discord.Status.dnd):
            await w.client.change_presence(status=status, activity=w.client.activity)
        assert [d['activities'] for d in w.wire().conn.data(3)] == [[HELLO]] * 2


# Members in the mentions of a message

MENTION = dict(payloads.user(3, username='three'), member={**payloads.member(3, nick='Trey'), 'roles': [str(GUILD)]})
del MENTION['member']['user']


def nicks(message):
    """None for those of whom the library knows only the user."""
    return [getattr(user, 'nick', None) for user in message.mentions]


@pytest.mark.asyncio
async def test_mention_in_an_edited_message():
    """The member isn't in the cache, as without the members intent. An edit is read for the event and for the cached message."""
    w = MessageWorld()
    w.discord.change('message', content='<@3>', mentions=[MENTION])
    given = copy.deepcopy(w.discord.message)
    w.discord.deliver()
    assert nicks(w.message) == ['Trey']
    events = dict((name, args) for name, *args in w.dispatched)
    [raw], [_, after] = events['raw_message_edit'], events['message_edit']
    assert nicks(raw.message) == nicks(after) == ['Trey']
    assert raw.data['mentions'] == given['mentions']

    w.dispatched.clear()
    w.discord.change('message', content='<@3>!')
    w.discord.deliver()
    [_, [before, after]] = [args for _, *args in w.dispatched]
    assert nicks(before) == nicks(after) == nicks(w.message) == ['Trey']


@pytest.mark.asyncio
async def test_mention_in_a_message_that_is_not_cached():
    w = MessageWorld(max_messages=None)
    w.discord.change('message', content='<@3>', mentions=[MENTION])
    w.discord.deliver()
    [[raw]] = [args for _, *args in w.dispatched]
    assert nicks(raw.message) == ['Trey'] and raw.data['mentions'] == [MENTION]


@pytest.mark.asyncio
async def test_mention_in_the_message_of_a_context_menu():
    """The library reads it for the command, and again for Interaction.namespace."""
    w = MessageWorld()
    message = payloads.message(MESSAGE, channel_id=str(TEXT), mentions=[MENTION])
    resolved = {'messages': {str(MESSAGE): message}}
    interaction = SimpleNamespace(_state=w.state, guild=w.guild, guild_id=GUILD, channel=w.guild.get_channel(TEXT))
    for _ in range(2):
        [target] = Namespace._get_resolved_items(interaction, copy.copy(resolved)).values()
        assert nicks(target) == ['Trey']


@pytest.mark.asyncio
async def test_mention_without_a_member():
    w = MessageWorld()
    w.discord.change('message', content='<@3>', mentions=[payloads.user(3)])
    w.discord.deliver()
    assert [type(user) for user in w.message.mentions] == [discord.User]
