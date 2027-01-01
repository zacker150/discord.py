"""The `before` object of an update event: everything that the object had before the event, and nothing of the event."""

import array
import importlib
import inspect
import pkgutil

import discord
import pytest

from discord.presences import ClientStatus
from discord.utils import SnowflakeList
from fakes import payloads
from fakes.clock import fake_clock
from state_world import World

TIME, LATER = '2024-01-01T00:00:00+00:00', '2024-01-02T00:00:00+00:00'


def slots(cls):
    """The names of all attributes that instances have, except caches of properties and weak references."""
    names = []
    for owner in cls.__mro__:
        declared = owner.__dict__.get('__slots__', ())
        for name in (declared,) if isinstance(declared, str) else declared:
            if name.startswith('__') and not name.endswith('__'):
                name = f'_{owner.__name__.lstrip("_")}{name}'
            if name != '__weakref__' and not name.startswith('_cs_'):
                names.append(name)
    return names


def content(value):
    """A value that a later change of the object doesn't reach. Objects that have an ID are represented by it."""
    if isinstance(value, dict):
        return {key: content(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, array.array)):
        return [content(item) for item in value]
    if hasattr(value, 'id'):
        return type(value), value.id
    if type(value).__module__.startswith('discord.') and slots(type(value)):
        return type(value), fields(value)
    return value


def fields(obj):
    return {name: content(getattr(obj, name)) for name in slots(type(obj)) if hasattr(obj, name)}


@pytest.mark.parametrize('cls, source', [
    (discord.User, discord.User),
    (discord.User, discord.ClientUser),  # The bot itself is cached as a ClientUser
    (discord.Member, discord.Member),
    (ClientStatus, ClientStatus),
])  # fmt: skip
def test_copy_has_every_slot(cls, source):
    original = source.__new__(source)
    for name in slots(source):
        setattr(original, name, SnowflakeList([1, 2]) if name == '_roles' else object())
    copied = cls._copy(original)
    for name in slots(cls):
        assert getattr(copied, name, 'missing') == getattr(original, name), name


def test_all_copy_methods():
    """A new class with a _copy method has to be in the test above."""
    found = set()
    for info in pkgutil.walk_packages(discord.__path__, 'discord.'):
        if info.name.endswith('__main__') or info.name.startswith('discord.types'):
            continue
        for cls in vars(importlib.import_module(info.name)).values():
            if inspect.isclass(cls) and '_copy' in vars(cls):
                found.add(cls.__name__)
    assert found == {'BaseUser', 'Member', 'ClientStatus'}


def user(**changes):
    return payloads.user(5, **changes)


OLD_MEMBER = payloads.member(5, user=user(system=True, banner='b', accent_color=1, public_flags=1))
STAGE = dict(id='6', guild_id='1', channel_id='12', topic='t', privacy_level=2, discoverable_disabled=False)
EVENT = dict(id='7', guild_id='1', channel_id='12', name='e', entity_type=1, status=1, privacy_level=2, user_count=3)
EVENT.update(scheduled_start_time=TIME, scheduled_end_time=None, description='d', image='i', entity_id=None)
SOUND = dict(guild_id='1', sound_id='8', name='s', volume=1.0, emoji_id=None, emoji_name='x', available=True)
THREAD = payloads.thread(13, parent_id='10', guild_id='1')
MESSAGE = payloads.message(9, channel_id='10', guild_id='1', author=user(), content='old')
ANSWER = dict(answer_id=1, poll_media=dict(text='a'))
POLL = dict(question=dict(text='q'), answers=[ANSWER], expiry=LATER, allow_multiselect=False, layout_type=1)
COUNT = dict(id=1, count=1, me_voted=False)
OVERWRITE = dict(id='1', type=0, allow='0', deny='1024')


def channel(id, kind, **changes):
    if kind in (2, 13):
        changes = dict(bitrate=64000, user_limit=0, **changes)
    return payloads.channel(id, type=kind, guild_id='1', **changes)


def guild(**changes):
    return payloads.guild(1, member_count=2, **changes)


def guild_update(**changes):
    """The same without what only GUILD_CREATE has."""
    extra = ('members', 'channels', 'threads', 'presences', 'voice_states', 'stage_instances', 'guild_scheduled_events')
    extra += ('soundboard_sounds', 'joined_at', 'large', 'unavailable', 'member_count')
    return {name: value for name, value in guild(**changes).items() if name not in extra}


def get_member(client):
    return client.get_guild(1).get_member(5)


def get_channel(id):
    return lambda client: client.get_channel(id)


# Event, the objects that it changes with the dispatched event of each, and the payloads that come before it and with it
UPDATES = {
    'member': (
        'GUILD_MEMBER_UPDATE', dict(member_update=get_member, user_update=lambda client: client.get_user(5)), [],
        dict(OLD_MEMBER, guild_id='1', nick='n', roles=['2'], avatar='a', banner='b', flags=2, pending=True, premium_since=TIME,
             communication_disabled_until=LATER, user=user(username='new', global_name='g', avatar='a', public_flags=2)),
    ),
    'presence': (
        'PRESENCE_UPDATE', dict(presence_update=get_member, user_update=lambda client: client.get_user(5)), [],
        dict(guild_id='1', user=user(username='new'), status='online', client_status=dict(web='online'),
             activities=[dict(name='game', type=0, created_at=1)]),
    ),
    'message': (
        'MESSAGE_UPDATE', dict(message_edit=lambda client: client.cached_messages[0]),
        [('MESSAGE_CREATE', dict(MESSAGE, poll=dict(POLL, results=dict(is_finalized=False, answer_counts=[COUNT])))),
         ('MESSAGE_REACTION_ADD', dict(channel_id='10', message_id='9', guild_id='1', user_id='5', emoji=dict(id=None, name='x'), type=0, burst=False))],
        dict(MESSAGE, content='new', edited_timestamp=TIME, pinned=True, embeds=[dict(type='rich', title='t')],
             poll=dict(POLL, results=dict(is_finalized=True, answer_counts=[dict(COUNT, count=2)]))),
    ),
    'text channel': (
        'CHANNEL_UPDATE', dict(guild_channel_update=get_channel(10)), [],
        channel(10, 0, name='new', topic='t', nsfw=True, rate_limit_per_user=5, position=3, permission_overwrites=[OVERWRITE]),
    ),
    'voice channel': (
        'CHANNEL_UPDATE', dict(guild_channel_update=get_channel(11)), [],
        channel(11, 2, name='new', rtc_region='r', position=3, permission_overwrites=[OVERWRITE]),
    ),
    'stage channel': (
        'CHANNEL_UPDATE', dict(guild_channel_update=get_channel(12)), [],
        channel(12, 13, name='new', topic='t', permission_overwrites=[OVERWRITE]),
    ),
    'category': (
        'CHANNEL_UPDATE', dict(guild_channel_update=get_channel(14)), [],
        channel(14, 4, name='new', position=3, permission_overwrites=[OVERWRITE]),
    ),
    'forum': (
        'CHANNEL_UPDATE', dict(guild_channel_update=get_channel(15)), [],
        channel(15, 15, name='new', topic='t', available_tags=[dict(id='1', name='t', moderated=False, emoji_id=None, emoji_name=None)],
                permission_overwrites=[OVERWRITE]),
    ),
    'thread': (
        'THREAD_UPDATE', dict(thread_update=lambda client: client.get_guild(1).get_thread(13)), [],
        dict(THREAD, name='new', rate_limit_per_user=5, message_count=3, thread_metadata=dict(THREAD['thread_metadata'], locked=True)),
    ),
    'guild': (
        'GUILD_UPDATE', dict(guild_update=lambda client: client.get_guild(1)), [],
        guild_update(name='new', description='d', roles=[payloads.role(1), payloads.role(3)], features=['COMMUNITY'], premium_tier=2, afk_channel_id='11'),
    ),
    'role': (
        'GUILD_ROLE_UPDATE', dict(guild_role_update=lambda client: client.get_guild(1).get_role(2)), [],
        dict(guild_id='1', role=payloads.role(2, name='new', permissions='8', position=4, hoist=True, mentionable=True)),
    ),
    'stage instance': (
        'STAGE_INSTANCE_UPDATE', dict(stage_instance_update=lambda client: client.get_guild(1).stage_instances[0]), [],
        dict(STAGE, topic='new', discoverable_disabled=True),
    ),
    'scheduled event': (
        'GUILD_SCHEDULED_EVENT_UPDATE', dict(scheduled_event_update=lambda client: client.get_guild(1).get_scheduled_event(7)), [],
        dict(EVENT, name='new', status=2, scheduled_end_time=LATER, user_count=4, image=None),
    ),
    'sound': (
        'GUILD_SOUNDBOARD_SOUND_UPDATE', dict(soundboard_sound_update=lambda client: client.get_guild(1).get_soundboard_sound(8)), [],
        dict(SOUND, name='new', volume=0.5, available=False),
    ),
}  # fmt: skip


@pytest.mark.parametrize('name', UPDATES)
@fake_clock
async def test_before(name):
    event, objects, first, data = UPDATES[name]
    channels = [channel(10, 0), channel(11, 2), channel(12, 13), channel(14, 4), channel(15, 15)]
    full = dict(roles=[payloads.role(1), payloads.role(2)], channels=channels, threads=[THREAD], members=[OLD_MEMBER])
    full.update(stage_instances=[STAGE], guild_scheduled_events=[EVENT], soundboard_sounds=[SOUND])
    async with World() as w:
        handle = w.state.parsers
        handle['GUILD_CREATE'](guild(**full))
        for earlier in first:
            handle[earlier[0]](earlier[1])
        old = {kind: fields(get(w.client)) for kind, get in objects.items()}
        seen = {}
        w.state.dispatch = lambda kind, *args: seen.setdefault(kind, args)
        handle[event](data)
        for kind in objects:
            before, after = seen[kind]
            assert fields(before) == old[kind], kind
            assert fields(after) != old[kind], f'the {kind} event of this test changes nothing'
