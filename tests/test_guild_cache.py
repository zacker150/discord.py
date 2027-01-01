"""What the library knows about a server after outages, new sessions and partial updates. See specs/guild-cache.

Each section has the name of a bug in the model, and its tests fail without the fix.
"""

from __future__ import annotations

import contextlib

import pytest

import discord
from fakes import payloads as p
from fakes.clock import fake_clock
from fakes.gateway import validate_event

GUILD = 10
BOT = 1
TEXT, STAGE, THREAD, EVENT, INSTANCE, SOUND, EMOJI, STICKER = 20, 30, 40, 50, 60, 70, 80, 90
START = '2027-01-01T00:00:00+00:00'


def text(id=TEXT, **changes):
    return p.channel(id, **changes)


def stage_channel(**changes):
    return p.channel(STAGE, type=13, bitrate=64000, user_limit=0, **changes)


def thread(**changes):
    return p.thread(THREAD, parent_id=str(TEXT), **changes)


def thread_member(user=BOT):
    return dict(id=str(THREAD), user_id=str(user), join_timestamp=START, flags=0)


def event():
    return dict(
        id=str(EVENT),
        guild_id=str(GUILD),
        channel_id=str(STAGE),
        name='event',
        scheduled_start_time=START,
        scheduled_end_time=None,
        privacy_level=2,
        status=2,
        entity_type=1,
        entity_id=str(INSTANCE),
        entity_metadata=None,
        recurrence_rule=None,
    )


def stage(event=None):
    return dict(
        id=str(INSTANCE),
        guild_id=str(GUILD),
        channel_id=str(STAGE),
        topic='topic',
        privacy_level=2,
        discoverable_disabled=False,
        guild_scheduled_event_id=event and str(event),
    )


def sound():
    return dict(sound_id=str(SOUND), guild_id=str(GUILD), name='s', volume=1.0, available=True, emoji_id=None, emoji_name=None)


def emoji(id=EMOJI):
    return dict(id=str(id), name='e', roles=[], require_colons=True, managed=False, animated=False, available=True)


def sticker(id=STICKER):
    return dict(id=str(id), name='s', description='', tags='', type=2, format_type=1, available=True, guild_id=str(GUILD))


def member(id, name=None, **changes):
    return p.member(id, user=p.user(id, username=name or f'user {id}', bot=id == BOT), **changes)


class World:
    """A client whose gateway events the test makes up. Nothing runs between them, so the tests need no event loop time."""

    def __init__(self, client):
        self.client, self.state = client, client._connection
        self.events = []
        self.state.dispatch = client.dispatch = lambda name, *args: self.events.append((name, *args))

    def send(self, name, /, **data):
        if name not in ('READY', 'GUILD_DELETE'):
            validate_event(name, data)
        self.state.parsers[name](data)

    def ready(self, guilds=(GUILD,)):
        self.send('READY', user=p.user(BOT, bot=True), guilds=[p.unavailable_guild(i) for i in guilds], shard=[0, 1])

    def create(self, members=(BOT,), count=None, **data):
        members = [member(m) if isinstance(m, int) else m for m in members]
        data = {'unavailable': False, 'member_count': len(members) if count is None else count, 'members': members, **data}
        self.send('GUILD_CREATE', **p.guild(GUILD, **data))

    def outage(self):
        self.send('GUILD_DELETE', id=str(GUILD), unavailable=True)

    def message(self, channel=TEXT, author=BOT, **data):
        self.send('MESSAGE_CREATE', **p.message(1000, channel_id=str(channel), guild_id=str(GUILD), author=p.user(author), **data))
        return self.state._messages[-1]

    @property
    def guild(self):
        return self.client.get_guild(GUILD)

    def names(self):
        return [name for name, *_ in self.events]


@contextlib.asynccontextmanager
async def world(sharded=False, **options):
    options = {'intents': discord.Intents.all(), 'chunk_guilds_at_startup': False, **options}
    client = discord.AutoShardedClient(shard_count=1, **options) if sharded else discord.Client(**options)
    await client._async_setup_hook()
    w = World(client)
    w.state.shard_count, w.state.shard_ids = 1, [0]
    w.ready()
    try:
        yield w
    finally:
        w.state.stop()
        await client.close()


# Leftovers: what was deleted during an outage stays in the cache


@fake_clock
async def test_outage_leaves_nothing_that_is_gone():
    async with world() as w:
        w.create(
            [BOT, 2],
            channels=[text(), stage_channel()],
            threads=[thread()],
            voice_states=[p.voice_state(2, channel_id=str(STAGE))],
            stage_instances=[stage()],
            guild_scheduled_events=[event()],
            soundboard_sounds=[sound()],
        )
        guild = w.guild
        lists = 'channels', 'threads', 'stage_instances', 'scheduled_events', 'soundboard_sounds'
        assert [len(getattr(guild, name)) for name in lists] == [2, 1, 1, 1, 1]
        assert guild.get_member(2).voice.channel.id == STAGE
        w.outage()
        w.events.clear()
        w.create([BOT, 2])
        assert w.guild is guild
        assert [len(getattr(guild, name)) for name in lists] == [0, 0, 0, 0, 0]
        assert guild.get_member(2).voice is None
        assert w.client.get_channel(TEXT) is w.client.get_channel(THREAD) is w.client.get_soundboard_sound(SOUND) is None
        assert w.names() == []  # As after a new session, nobody is told what was deleted meanwhile


@fake_clock
async def test_outage_brings_what_is_new():
    async with world() as w:
        w.create(channels=[text()])
        w.outage()
        w.create(channels=[text(name='renamed'), stage_channel()], stage_instances=[stage()])
        assert {c.name for c in w.guild.channels} == {'renamed', 'channel'} and w.guild.stage_instances[0].id == INSTANCE


@fake_clock
async def test_guild_update_keeps_what_it_does_not_have():
    async with world() as w:
        w.create(channels=[text()], threads=[thread()], stage_instances=[stage()], guild_scheduled_events=[event()])
        data = p.guild(GUILD, name='renamed')
        gateway_only = 'channels threads members voice_states presences stage_instances guild_scheduled_events soundboard_sounds'
        w.send('GUILD_UPDATE', **{key: value for key, value in data.items() if key not in gateway_only.split()})
        assert w.guild.name == 'renamed' and len(w.guild.members) == 1
        assert w.guild.channels and w.guild.threads and w.guild.stage_instances and w.guild.scheduled_events


# GlobalLeftovers: Client.get_emoji finds emojis that are gone


@pytest.mark.parametrize('how', ['outage', 'update'])
@fake_clock
async def test_emojis_of_the_client_are_those_of_its_guilds(how):
    async with world() as w:
        w.create(emojis=[emoji(), emoji(81)], stickers=[sticker(), sticker(91)])
        old = w.client.get_emoji(EMOJI)
        if how == 'outage':
            w.outage()
            w.create(emojis=[emoji(81), emoji(82)], stickers=[sticker(91)])
        else:
            w.send('GUILD_UPDATE', **p.guild(GUILD, emojis=[emoji(81), emoji(82)], stickers=[sticker(91)]))
        assert old is not None and w.client.get_emoji(EMOJI) is w.client.get_sticker(STICKER) is None
        assert list(w.client.emojis) == list(w.guild.emojis) and [e.id for e in w.client.emojis] == [81, 82]
        assert list(w.client.stickers) == list(w.guild.stickers) and [s.id for s in w.client.stickers] == [91]
        assert all(w.client.get_emoji(e.id) is e and e.guild is w.guild for e in w.guild.emojis)
        w.send('GUILD_DELETE', id=str(GUILD))
        assert not w.client.emojis and not w.client.stickers


# RestStores: the reply to fetch_guild puts its emojis into the cache of the client


@fake_clock
async def test_fetched_guild_leaves_the_cache_alone():
    async with world() as w:
        w.create(emojis=[emoji()], stickers=[sticker()])
        cached = w.client.get_emoji(EMOJI)

        async def get_guild(*args, **kwargs):
            reply = p.guild(GUILD, emojis=[emoji(), emoji(81)], stickers=[sticker(), sticker(91)])
            # The events overtake the reply
            w.send('GUILD_EMOJIS_UPDATE', guild_id=str(GUILD), emojis=[emoji()])
            w.send('GUILD_STICKERS_UPDATE', guild_id=str(GUILD), stickers=[sticker()])
            return reply

        w.client.http.get_guild = get_guild
        fetched = await w.client.fetch_guild(GUILD)
        assert [e.id for e in fetched.emojis] == [EMOJI, 81] and [s.id for s in fetched.stickers] == [STICKER, 91]
        assert cached is not None and w.client.get_emoji(EMOJI) is w.guild.emojis[0]
        assert [e.id for e in w.client.emojis] == [EMOJI] and [s.id for s in w.client.stickers] == [STICKER]


# SecondGuild: the bot is removed and joins again, without hearing of the first. Then there are two Guild objects.


@fake_clock
async def test_join_keeps_a_guild_that_is_cached():
    async with world() as w:
        w.create(channels=[text()], emojis=[emoji()])
        guild, message = w.guild, w.message()
        w.outage()
        data = p.guild(GUILD, channels=[text()], members=[member(BOT)])
        del data['unavailable']
        w.send('GUILD_CREATE', **data)
        assert w.guild is guild is message.guild and not guild.unavailable
        assert w.client.get_emoji(EMOJI) is None
