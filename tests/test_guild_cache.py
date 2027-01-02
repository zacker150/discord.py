"""What the library knows about a server after outages, new sessions and partial updates. See specs/guild-cache.

Each section has the name of a bug in the model, and its tests fail without the fix.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import random
import time
import weakref

import pytest

import discord
from discord.gateway import PresenceRatelimiter
import state_world as gateway_world
from fakes import clock, payloads as p
from fakes.clock import fake_clock, settle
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


def presence(id, user=None, **changes):
    data = dict(user={'id': str(id), **(user or {})}, guild_id=str(GUILD), status='online', activities=[])
    return {**data, 'client_status': {'desktop': 'online'}, **changes}


def big_guild(ids, id=1):
    """For the fake gateway, whose GUILD_CREATE has only the bot, because the others are offline."""
    return p.guild(id, member_count=len(ids), large=True, members=[gateway_world.member(i) for i in sorted(ids)])


class World:
    """A client whose gateway events the test makes up. Nothing runs between them, so the tests need no event loop time."""

    def __init__(self, client):
        self.client, self.state = client, client._connection
        self.events = []
        self.state.dispatch = client.dispatch = lambda name, *args: self.events.append((name, *args))
        self.nonces = []  # Of the requests for members
        self.state._get_websocket = lambda *args, **kwargs: self
        self._presence_limiter = PresenceRatelimiter(self)  # It has the presence of guild.me

    async def wait_for_room(self):
        pass

    def count_background(self):
        pass

    async def request_chunks(self, *args, nonce, **kwargs):
        self.nonces.append(nonce)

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

    async def request(self, query=False, **options):
        """Somebody asks for all members, or for some."""
        task = asyncio.create_task(self.guild.query_members('u', **options) if query else self.guild.chunk(**options))
        await settle()
        return task

    def answer(self, members, nonce=None, chunk=0, of=1):
        members = [member(m) if isinstance(m, int) else m for m in members]
        data = dict(guild_id=str(GUILD), members=members, chunk_index=chunk, chunk_count=of, nonce=nonce or self.nonces[-1])
        self.send('GUILD_MEMBERS_CHUNK', **data)

    async def chunk(self, members, **options):
        task = await self.request(**options)
        self.answer(members)
        return await task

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


# Ghosts: members who left during an outage stay for good


NO_PRESENCES = discord.Intents.all()
NO_PRESENCES.presences = False
VOICE = discord.MemberCacheFlags.none()
VOICE.voice = True


def ids(w):
    return {m.id for m in w.guild.members}


@fake_clock
async def test_complete_snapshot_drops_who_left():
    async with world() as w:
        w.create([BOT, 2, 3])
        w.outage()
        w.create([BOT, 3])
        assert ids(w) == {BOT, 3} and w.guild.chunked


@fake_clock
async def test_incomplete_snapshot_keeps_who_may_be_there():
    async with world() as w:
        w.create([BOT, 2, 3], presences=[presence(2)])
        kept, me = w.guild.get_member(2), w.guild.me
        assert kept.status is discord.Status.online
        w.outage()
        w.create([BOT], count=3)
        assert ids(w) == {BOT, 2, 3} and w.guild.get_member(2) is kept and w.guild.me == me
        assert not w.guild.chunked  # As many as Discord counts, but they may be others
        assert kept.status is discord.Status.offline  # Who is online is in the snapshot


@fake_clock
async def test_own_member_always_stays():
    async with world() as w:
        w.create([BOT, 2])
        me = w.guild.me
        w.outage()
        w.create([2], count=2)
        assert w.guild.me is me and w.guild.chunked


@pytest.mark.parametrize('cache', [True, False])
@fake_clock
async def test_answer_tells_who_is_there(cache):
    """`cache` is whether the library caches members by itself."""
    flags = discord.MemberCacheFlags.all() if cache else discord.MemberCacheFlags.none()
    async with world(member_cache_flags=flags) as w:
        w.create([BOT, 2, 3, 4])
        if not cache:
            await w.chunk([BOT, 2, 3, 4], cache=True)
        w.outage()
        w.create([BOT], count=4)
        kept = w.guild.get_member(2)
        members = await w.chunk([BOT, member(2, nick='new', roles=['77']), 4, 5], cache=cache)
        assert {m.id for m in members} == {BOT, 2, 4, 5}
        assert ids(w) == ({BOT, 2, 4, 5} if cache else {BOT, 2, 4})
        assert w.guild.get_member(2) is kept and kept.nick == 'new' and list(kept._roles) == [77]
        assert w.guild.chunked == cache


@fake_clock
async def test_half_an_answer_drops_nobody():
    async with world() as w:
        w.create([BOT, 2, 3, 4])
        w.outage()
        w.create([BOT], count=3)
        task = await w.request()
        w.answer([BOT, 2], of=2)
        assert ids(w) == {BOT, 2, 3, 4} and not w.guild.chunked
        w.answer([4], chunk=1, of=2)
        assert {m.id for m in await task} == ids(w) == {BOT, 2, 4} and w.guild.chunked


@fake_clock
async def test_query_drops_nobody():
    async with world() as w:
        w.create([BOT, 2, 3])
        w.outage()
        w.create([BOT], count=3)
        await w.chunk([2], query=True)
        assert ids(w) == {BOT, 2, 3} and not w.guild.chunked


@fake_clock
async def test_events_tell_who_is_there():
    async with world() as w:
        w.create([BOT, 2, 3, 4])
        w.outage()
        w.create([BOT], count=3)
        w.events.clear()
        # 2 has left and comes back, 3 is there and leaves, and 4 left and came back during the outage
        w.send('GUILD_MEMBER_ADD', guild_id=str(GUILD), **member(2, nick='back'))
        w.send('GUILD_MEMBER_REMOVE', guild_id=str(GUILD), user=p.user(3))
        update = member(4, joined_at=START, avatar=None, banner=None)
        w.send('GUILD_MEMBER_UPDATE', guild_id=str(GUILD), **update)
        assert ids(w) == {BOT, 2, 4} and w.guild.member_count == 3 and w.guild.chunked
        assert w.guild.get_member(2).nick == 'back' and w.guild.get_member(4).joined_at.isoformat() == START
        assert w.names() == ['member_join', 'member_remove', 'raw_member_remove', 'member_update']


@fake_clock
async def test_only_members_in_voice_are_cached():
    async with world(member_cache_flags=VOICE, intents=NO_PRESENCES) as w:
        voice = [p.voice_state(2, channel_id=str(STAGE)), p.voice_state(3, channel_id=str(STAGE))]
        w.create([BOT, 2, 3], count=9, channels=[stage_channel()], voice_states=voice)
        w.outage()
        w.create([BOT, 3], count=9, channels=[stage_channel()], voice_states=voice[1:])
        assert ids(w) == {BOT, 3}


@pytest.mark.parametrize('change', ['nobody', 'left', 'one for another'])
@fake_clock
async def test_library_loads_the_members_again(change):
    """With the fake gateway: the client asks for all members after the outage, and ends with the right ones."""
    before = set(range(1, 301))
    after = before - ({2, 3} if change == 'left' else {2} if change == 'one for another' else set())
    after |= {301} if change == 'one for another' else set()
    online = gateway_world.World(1, manual=False)
    online.gateway.guilds['1'] = big_guild(before)
    async with online as w:
        await w.until(w.client.is_ready)
        guild = w.client.get_guild(1)
        assert {m.id for m in guild.members} == before and guild.chunked
        await w.down(1)
        w.events.clear()
        w.gateway.available(big_guild(after))
        await w.flush()
        assert not guild.chunked and w.count('guild_available', 1) == 1
        await asyncio.sleep(60)  # Discord takes one request for all members in 30 seconds
        assert {m.id for m in guild.members} == after and guild.chunked and guild.member_count == len(after)
        assert w.count('guild_available', 1) == 1


# The library loads the members after an outage in the background, and leaves room for everything else that the bot sends.


FEW = {1, 2, 3, gateway_world.BOT}


@contextlib.asynccontextmanager
async def loaded(*guilds, **options):
    """The guilds have all their members, and Discord takes requests for them again."""
    first, later = guilds[:100], guilds[100:]  # The login needs no more than a minute
    w = gateway_world.World(*first, manual=False, intents=NO_PRESENCES, **options)  # So GUILD_CREATE has only the bot
    w.gateway.guilds.update({str(i): big_guild(FEW, i) for i in first})
    async with w:
        await w.until(w.client.is_ready)
        await asyncio.sleep(120)
        await back(w, *later)
        await asyncio.sleep(120)
        assert len(w.client.guilds) == len(guilds) and all(g.chunked for g in w.client.guilds)
        w.asked = lambda *shard: [int(r['guild_id']) for r in w.requests(*shard)[len(before[shard or (0,)]) :]]
        before = {(shard,): w.requests(shard) for shard in range(w.shards or 1)}
        yield w


async def outage(w, *guilds):
    for id in guilds:
        w.gateway.delete(id, outage=True)
    await w.flush()


async def back(w, *guilds):
    for id in guilds:
        w.gateway.available(big_guild(FEW, id))
    await w.flush()


def use_up_reloads(w, shard=0):
    """No more reloads in the next 60 seconds. The bot itself can send."""
    limiter = w.ws(shard)._rate_limiter
    limiter.background.extend([time.monotonic()] * (limiter.max // 2))


def chunked(w):
    return [g.id for g in w.client.guilds if g.chunked]


@fake_clock
async def test_mass_outage_leaves_room_for_other_sends(caplog):
    guilds = range(1, 151)  # More than the 110 sends that the library allows itself in a minute
    async with loaded(*guilds) as w:
        await outage(w, *guilds)
        w.events.clear()
        caplog.clear()
        await back(w, *guilds)
        assert sorted(w.events) == [('guild_available', i) for i in guilds]
        loop = asyncio.get_running_loop()
        for _ in range(240):
            start = loop.time()
            await w.ws().voice_state(999, None)  # A guild without the bot, so nothing happens
            assert loop.time() == start
            await asyncio.sleep(2)
        assert chunked(w) == [*guilds] and sorted(w.asked()) == [*guilds]
        assert not caplog.records and w.state._chunk_requests == {}


class NoLoop(dict):
    """After a big outage, thousands of requests wait. The library gets so many events that it mustn't look at each of them."""

    def __iter__(self):
        raise AssertionError('An event looks at the requests of all guilds')

    keys = values = items = __iter__


@fake_clock
async def test_events_do_not_look_at_the_whole_queue():
    async with world() as w:
        w.create([BOT, 2, 3])
        w.outage()
        w.create([BOT], count=4)
        tasks = [await w.request(), await w.request(query=True)]
        w.state._chunk_requests = NoLoop(w.state._chunk_requests)
        here = dict(guild_id=str(GUILD))
        w.send('PRESENCE_UPDATE', **presence(2, p.user(2, username='new')))
        w.send('GUILD_MEMBER_UPDATE', **{**member(2), 'avatar': None, 'banner': None, **here})
        w.send('GUILD_MEMBER_ADD', **member(5), **here)
        w.send('GUILD_MEMBER_REMOVE', user=p.user(5), **here)
        w.send('GUILD_UPDATE', **p.guild(GUILD, member_count=4))
        w.send('GUILD_CREATE', **p.guild(11, unavailable=False, members=[member(BOT)], member_count=1))
        w.send('GUILD_DELETE', id='11', unavailable=True)
        w.send('GUILD_CREATE', **p.guild(11, unavailable=False, members=[member(BOT)], member_count=1))
        w.send('GUILD_DELETE', id='11')
        w.answer([2], nonce=w.nonces[1])
        w.answer([BOT, 2, 3, 4], nonce=w.nonces[0])
        assert len(w.state._chunk_requests) == 0
        w.state._chunk_requests = {}
        assert [len(await task) for task in tasks] == [4, 1] and w.guild.chunked


@fake_clock
async def test_second_outage_before_the_answers():
    guilds = range(1, 81)
    async with loaded(*guilds) as w:
        for manual in True, False:
            w.wire().conn.manual_members = manual
            await outage(w, *guilds)
            await back(w, *guilds)
        for _ in range(120):
            await asyncio.sleep(2)
            # Only the reloads have sent anything
            assert sum(at > time.monotonic() - 60 for at in w.ws()._rate_limiter.sent) <= 55
        assert chunked(w) == [*guilds] and w.asked().count(1) == 2


@fake_clock
async def test_chunk_that_an_outage_interrupts_goes_first():
    async with loaded(1, 2) as w:
        w.wire().conn.manual_members = True
        task = w.chunk(2)
        await settle()
        w.wire().conn.manual_members = False
        await outage(w, 1, 2)
        use_up_reloads(w)
        await asyncio.sleep(30)  # Discord takes one request for all members in 30 seconds
        await back(w, 1, 2)
        assert {m.id for m in await asyncio.wait_for(task, 1)} == FEW and w.asked() == [2, 2] and chunked(w) == [2]


@fake_clock
async def test_members_are_loaded_although_the_send_for_a_caller_fails():
    async with loaded(1) as w:
        w.wire().conn.manual_members = True
        task = w.chunk(1)
        await settle()
        await outage(w, 1)
        await back(w, 1)
        w.behave(broken=True)
        await asyncio.sleep(31)  # Discord takes one request for all members in 30 seconds
        with pytest.raises(ConnectionResetError):
            await task
        await w.reconnect()
        await asyncio.sleep(60)
        assert chunked(w) == [1] and len(w.requests()) == 1


@fake_clock
async def test_joined_guild_loads_before_its_event_also_after_an_outage():
    async with gateway_world.World() as w:
        await w.log_in()
        await w.join(7, gateway_world.BIG)
        await w.down(7)
        await w.up(7, members=gateway_world.BIG)
        assert w.count('guild_join', 7) == w.count('guild_available', 7) == 0
        await asyncio.sleep(60)
        assert w.count('guild_join', 7) == 1


@pytest.mark.parametrize('end', ['close', 'session', 'removed', 'outage', 'resumed', 'chunk', 'error', 'unsent', 'broken'])
@fake_clock
async def test_reloads_end(end):
    """Three guilds wait for their turn when something happens."""
    async with loaded(1, 2, 3) as w:
        await outage(w, 1, 2, 3)
        use_up_reloads(w)
        await back(w, 1, 2, 3)
        await asyncio.sleep(5)
        assert w.asked() == chunked(w) == []
        if end == 'close':
            tasks = [request.sending for request in w.state._chunk_requests.values()]
            await w.client.close()
            await settle()
            assert len(tasks) == 3 and all(task.done() for task in tasks) and w.state._chunk_requests == {}
            await asyncio.sleep(600)
            assert w.asked() == []
            return
        if end == 'session':
            await w.new_session()
            await asyncio.sleep(600)
            assert sorted(int(r['guild_id']) for r in w.requests()) == [1, 2, 3]
        elif end == 'removed':
            await w.gone(1)
            await asyncio.sleep(600)
            assert w.asked() == chunked(w) == [2, 3]
        elif end == 'outage':
            await w.down(1)
            await asyncio.sleep(600)
            assert w.asked() == chunked(w) == [2, 3]
            await back(w, 1)
            await asyncio.sleep(60)
            assert w.asked() == [2, 3, 1]
        elif end == 'resumed':
            await w.reconnect()
            await asyncio.sleep(600)
            assert [int(r['guild_id']) for r in w.requests()] == [1, 2, 3]
        elif end == 'broken':
            w.behave(broken=True)  # No send works until there is a new connection
            await asyncio.sleep(600)
            await w.reconnect()
            await asyncio.sleep(600)
            assert sorted(int(r['guild_id']) for r in w.requests()) == [1, 2, 3]
        elif end == 'unsent':
            w.ws().wait_for_room = None
            await asyncio.sleep(600)
            assert w.asked() == [1]
            await w.reconnect()
            await asyncio.sleep(600)
            assert sorted(int(r['guild_id']) for r in w.requests()) == [2, 3]
        elif end == 'chunk':
            # Somebody waits for it, so it doesn't have to wait for room
            assert {m.id for m in await asyncio.wait_for(w.chunk(3), 1)} == FEW and w.asked() == chunked(w) == [3]
            await asyncio.sleep(600)
            assert w.asked() == [3, 1, 2]
        else:
            request = w.state._chunk_requests[1]
            request.start_over = lambda ws: 1 / 0
            await asyncio.sleep(600)
            assert w.asked() == chunked(w) == [2, 3]
            del request.start_over
            await w.chunk(1)
            assert w.asked() == [2, 3, 1]
        assert chunked(w) == [g.id for g in w.client.guilds] and w.state._chunk_requests == {}


@pytest.mark.parametrize('per_minute, minutes', [(55, 1), (60, 1), (100, 4), (120, 31)])
@fake_clock
async def test_reloads_beside_a_bot_that_sends_all_the_time(per_minute, minutes):
    """All servers are loaded in the end, and the bot itself hardly waits longer than without the reloads."""
    guilds = range(1, 31)
    longest = []
    for reloads in False, True:
        async with loaded(*guilds) as w:
            loop = asyncio.get_running_loop()
            waits = []

            async def steady():
                while True:
                    start = loop.time()
                    await w.ws().voice_state(999, None)  # A guild without the bot, so nothing happens
                    waits.append(loop.time() - start)
                    await asyncio.sleep(60 / per_minute)

            task = asyncio.create_task(steady())
            await asyncio.sleep(120)
            if reloads:
                await outage(w, *guilds)
                await back(w, *guilds)
            await asyncio.sleep(60 * minutes + 1)
            assert chunked(w) == [*guilds] and len(w.asked()) == (30 if reloads else 0)
            task.cancel()
            longest.append(max(waits))
    assert longest[1] <= longest[0] + 0.01 and (per_minute > 110 or longest == [0, 0])


@fake_clock
async def test_reload_counts_when_it_goes_out():
    guilds = range(1, 57)
    async with loaded(*guilds) as w:
        await outage(w, *guilds)
        w.use_up_rate_limit()
        await back(w, *guilds)
        await asyncio.sleep(30)
        w.use_up_rate_limit()
        await asyncio.sleep(55)
        assert w.asked() == []  # After 60 seconds the first one waits for its turn, which comes after 90
        await asyncio.sleep(60)
        assert len(w.asked()) == 55
        await asyncio.sleep(10)
        assert len(w.asked()) == 56


@fake_clock
async def test_request_of_the_login_goes_first_also_after_an_outage(caplog):
    w = gateway_world.World(1, manual=False, intents=NO_PRESENCES)
    w.gateway.guilds['1'] = {**big_guild(FEW), 'member_count': 400_000}  # The library waits 40 seconds for the answer
    w.behavior.manual_members = True
    async with w:
        await w.until(w.requests)
        await asyncio.sleep(5)  # By then it expects no more servers
        use_up_reloads(w)
        await outage(w, 1)
        w.wire().conn.manual_members = False
        w.gateway.available({**big_guild(FEW), 'member_count': 400_000})
        await w.flush()
        await asyncio.sleep(30)  # Discord takes one request for all members in 30 seconds
        assert len(w.requests()) == 2 and w.client.is_ready() and not caplog.records


@pytest.mark.parametrize('shards', [None, 1])
@fake_clock
async def test_request_that_the_login_gave_up_is_in_the_background_after_an_outage(shards):
    w = gateway_world.World(1, manual=False, intents=NO_PRESENCES, shards=shards)
    w.gateway.guilds['1'] = big_guild(FEW)
    w.behavior.manual_members = True
    async with w:
        await w.until(w.client.is_ready)  # After 5 seconds without an answer
        assert len(w.requests()) == 1
        use_up_reloads(w)
        await outage(w, 1)
        await back(w, 1)
        await asyncio.sleep(40)
        assert len(w.requests()) == 1
        await asyncio.sleep(30)
        assert len(w.requests()) == 2


@fake_clock
async def test_request_that_the_library_gave_up_is_in_the_background_after_an_outage():
    async with gateway_world.World(manual=False, intents=NO_PRESENCES) as w:
        await w.until(w.client.is_ready)
        w.use_up_rate_limit()
        w.gateway.join(big_guild(FEW, 7))
        await w.flush()
        await asyncio.sleep(30)
        assert w.count('guild_join', 7) == 1 and w.requests() == []
        await outage(w, 7)
        use_up_reloads(w)
        await back(w, 7)
        await asyncio.sleep(40)
        assert w.requests() == [] and not w.ws().is_ratelimited()
        await asyncio.sleep(30)
        assert len(w.requests()) == 1


@fake_clock
async def test_shards_do_not_wait_for_each_other():
    async with loaded(1, gateway_world.OTHER_SHARD, shards=2) as w:
        await outage(w, 1, gateway_world.OTHER_SHARD)
        use_up_reloads(w)
        await back(w, 1, gateway_world.OTHER_SHARD)
        await asyncio.sleep(5)
        assert w.asked(0) == [] and w.asked(1) == chunked(w) == [gateway_world.OTHER_SHARD]
        await asyncio.sleep(60)
        assert w.asked(0) == [1]


def test_reloads_after_a_restart_in_another_event_loop():
    client = discord.Client(intents=NO_PRESENCES)

    async def start():
        await client._async_setup_hook()
        client._connection.shard_count = 1
        w = World(client)
        w.room = asyncio.Event()
        w.wait_for_room = w.room.wait
        w.ready([GUILD, 11])
        await asyncio.sleep(10)
        for count in 1, 3:
            for id in GUILD, 11:
                w.send('GUILD_CREATE', **p.guild(id, unavailable=False, member_count=count, members=[member(BOT)]))
        await settle()
        assert w.nonces == []
        w.room.set()
        await settle()
        assert len(w.nonces) == 2
        w.state.stop()

    clock.run(start())
    clock.run(start())


# OldAnswer: an answer that was made before the outage and arrives after it brings back who left


@fake_clock
async def test_answer_from_before_the_outage_does_not_count():
    async with world() as w:
        w.create([BOT, 2, 3], count=4)
        task = await w.request()
        old = w.nonces[-1]
        w.outage()
        w.create([BOT], count=3)  # 2 and 4 have left, and 5 is new
        w.answer([BOT, 2, 3, 4], old)
        await settle()
        assert not task.done() and ids(w) == {BOT, 2, 3}
        await asyncio.sleep(31)  # Discord takes one request for all members in 30 seconds
        assert w.nonces[-1] != old
        w.answer([BOT, 3, 5])
        assert {m.id for m in await task} == ids(w) == {BOT, 3, 5} and w.guild.chunked


@fake_clock
async def test_old_answer_to_a_query_brings_nobody_back():
    async with world() as w:
        w.create([BOT, 2, 3])
        task = await w.request(query=True, cache=True)
        w.outage()
        w.create([BOT, 3])
        w.answer([2])
        assert [m.id for m in await task] == [2] and ids(w) == {BOT, 3} and w.guild.chunked
        # An outage of another guild changes nothing
        w.send('GUILD_CREATE', **p.guild(11, unavailable=False, member_count=1, members=[member(BOT)]))
        task = await w.request(query=True, cache=True)
        w.send('GUILD_CREATE', **p.guild(11, unavailable=False, member_count=1, members=[member(BOT)]))
        w.answer([4])
        await task
        assert ids(w) == {BOT, 3, 4}


# StaleUser: a user that is known already keeps the old name


@fake_clock
async def test_join_brings_the_current_name():
    async with world() as w:
        w.create([BOT, 2], channels=[text()])
        message = w.message(author=2)
        w.send('GUILD_MEMBER_REMOVE', guild_id=str(GUILD), user=p.user(2, username='user 2'))
        w.events.clear()
        w.send('GUILD_MEMBER_ADD', guild_id=str(GUILD), **member(2, 'renamed'))
        assert w.guild.get_member(2).name == message.author.name == w.client.get_user(2).name == 'renamed'
        assert w.names() == ['user_update', 'member_join']
        assert [user.name for user in w.events[0][1:]] == ['user 2', 'renamed']


@fake_clock
async def test_outage_brings_current_names():
    async with world() as w:
        w.create([BOT, 2, 3])
        user = w.client.get_user(2)
        w.outage()
        w.create([BOT, member(2, 'renamed')], count=3)
        assert w.client.get_user(2) is user and user.name == w.guild.get_member(2).name == 'renamed'
        await w.chunk([BOT, member(2, 'renamed'), member(3, 'renamed too')])
        assert w.client.get_user(3).name == w.guild.get_member(3).name == 'renamed too'


@fake_clock
async def test_answer_does_not_undo_a_newer_name():
    async with world() as w:
        w.create([BOT, 2, 3])
        w.outage()
        w.create([BOT], count=3)
        task = await w.request()
        w.send('PRESENCE_UPDATE', **presence(2, p.user(2, username='newest')))
        w.send('PRESENCE_UPDATE', **presence(2))
        w.answer([BOT, member(2, 'older'), member(3, 'renamed')])
        await task
        assert w.guild.get_member(3).name == 'renamed'
        assert w.guild.get_member(2).name == 'newest' and w.guild.get_member(2).status is discord.Status.online


@pytest.mark.parametrize('how', ['presence', 'update', 'join', 'snapshot'])
@fake_clock
async def test_answer_does_not_undo_what_another_guild_has_said(how):
    """Members share their user. The answer is from before the event, which comes first."""
    here = {'guild_id': '11'}
    old = dict(global_name='Old', public_flags=64, avatar='a' * 32, avatar_decoration_data={'asset': 'b', 'sku_id': '5'})
    new = dict(global_name='New', avatar='c' * 32) if how == 'presence' else dict(avatar='c' * 32)
    new = p.user(2, username='newest', **new)
    if how != 'presence':  # Then a field that isn't there has no value
        new = {key: new[key] for key in ('id', 'username', 'discriminator', 'avatar', 'global_name')}
    async with world() as w:
        others = [member(BOT)] if how == 'join' else [member(BOT), p.member(2, user=p.user(2, **old))]
        w.create([BOT, p.member(2, user=p.user(2, **old)), 3])
        w.send('GUILD_CREATE', **p.guild(11, members=others, member_count=len(others)))
        w.outage()
        w.create([BOT], count=3)
        task = await w.request()
        if how == 'presence':
            w.send('PRESENCE_UPDATE', **presence(2, new, **here))
        elif how == 'snapshot':
            w.send('GUILD_DELETE', id='11', unavailable=True)
            w.send('GUILD_CREATE', **p.guild(11, members=[member(BOT), {**member(2), 'user': new}], member_count=2))
        elif how == 'join':
            w.send('GUILD_MEMBER_ADD', **{**member(2), 'user': new, **here})
        else:
            w.send('GUILD_MEMBER_UPDATE', **{**member(2), 'user': new, 'avatar': None, 'banner': None, **here})
        user = w.client.get_user(2)
        fields = 'name discriminator global_name _avatar _public_flags _avatar_decoration_data _primary_guild'.split()
        now = [getattr(user, field) for field in fields]
        assert user.name == 'newest' and user.global_name == ('New' if how == 'presence' else None)
        w.answer([BOT, p.member(2, user=p.user(2, username='older', **old)), 3])
        await task
        assert w.guild.chunked and w.guild.get_member(2)._user is w.client.get_guild(11).get_member(2)._user is user
        assert [getattr(user, field) for field in fields] == now


@fake_clock
async def test_answer_is_newer_than_an_event_from_before_the_send():
    """The send can wait for the rate limit. Discord makes the answer after that."""
    async with world() as w:
        w.create([BOT, member(2, 'old'), 3])
        w.send('GUILD_CREATE', **p.guild(11, members=[member(BOT), member(2, 'old')], member_count=2))
        w.outage()
        w.create([BOT], count=3)
        limit, request_chunks = asyncio.Event(), w.request_chunks

        async def limited(*args, **kwargs):
            await limit.wait()
            await request_chunks(*args, **kwargs)

        w.request_chunks = limited
        task = await w.request()
        w.send('GUILD_MEMBER_UPDATE', **{**member(2, 'old'), 'avatar': None, 'banner': None, 'guild_id': '11'})
        assert w.nonces == []
        limit.set()
        await settle()
        # The bot has heard nothing of the new name
        w.answer([BOT, member(2, 'new'), 3])
        await task
        assert w.guild.chunked and w.client.get_user(2).name == 'new'


# PartialUser: a presence update with only some fields of the user raises KeyError


FIELDS = {
    'username': ('name', 'new'),
    'discriminator': ('discriminator', '1234'),
    'global_name': ('global_name', 'New'),
    'avatar': ('_avatar', 'a' * 32),
    'public_flags': ('_public_flags', 64),
    'avatar_decoration_data': ('_avatar_decoration_data', {'asset': 'b' * 32, 'sku_id': '5'}),
    'primary_guild': ('_primary_guild', {'identity_guild_id': '5', 'identity_enabled': True, 'tag': 'T', 'badge': 'c'}),
}


@pytest.mark.parametrize('field', FIELDS)
@fake_clock
async def test_presence_with_one_field_of_the_user(field):
    attribute, new = FIELDS[field]
    async with world() as w:
        old = {
            **{key: value for key, (_, value) in FIELDS.items()},
            'username': 'old',
            'discriminator': '1',
            'global_name': None,
            'avatar': None,
            'public_flags': 1,
        }
        w.create([BOT, p.member(2, user=p.user(2, **{**old, **({field: None} if field in ('avatar_decoration_data', 'primary_guild') else {})}))])
        user = w.client.get_user(2)
        before = {name: getattr(user, name) for name, _ in FIELDS.values()}
        w.events.clear()
        w.send('PRESENCE_UPDATE', **presence(2, {field: new}))
        assert {name: getattr(user, name) for name, _ in FIELDS.values()} == {**before, attribute: new}
        assert w.names() == ['user_update', 'presence_update']
        assert getattr(w.events[0][1], attribute) == before[attribute] and w.events[0][2] is user
        assert w.guild.get_member(2).status is discord.Status.online


@fake_clock
async def test_presence_can_take_the_avatar_away():
    async with world() as w:
        w.create([BOT, p.member(2, user=p.user(2, avatar='a' * 32))])
        w.send('PRESENCE_UPDATE', **presence(2, {'avatar': None}))
        assert w.guild.get_member(2).avatar is None and w.guild.get_member(2).name == 'user'


@fake_clock
async def test_answer_does_not_undo_what_two_presences_have_said():
    async with world() as w:
        w.create([BOT, 2, 3])
        w.outage()
        w.create([BOT], count=3)
        task = await w.request()
        w.send('PRESENCE_UPDATE', **presence(2, {'username': 'newest'}))
        w.send('PRESENCE_UPDATE', **presence(2, {'avatar': 'a' * 32}))
        w.answer([BOT, member(2, 'older'), 3])
        await task
        user = w.client.get_user(2)
        assert user.name == 'newest' and user._avatar == 'a' * 32


class Discord:
    """Three guilds with the same members. An answer has what was true at some time since the request was sent."""

    guilds, users = (10, 11, 12), (2, 3, 4)

    def __init__(self, w, rng):
        self.w, self.rng, self.count = w, rng, 0
        self.now = {user: self.profile() for user in self.users}
        self.sent = {}  # By guild: the nonce of the last request, and who was what since
        self.heard = []  # Which fields of which user an event had
        self.old = []  # Answers to requests that were sent again
        self.broken = False
        w.state._get_websocket = self.get_websocket
        self.connect()

    def get_websocket(self, *args, **kwargs):
        return self.connection

    def connect(self):
        self.connection = contextlib.nullcontext()  # Any new object
        self.connection.wait_for_room, self.connection.count_background = self.w.wait_for_room, self.w.count_background
        self.connection.request_chunks, self.broken = self.request_chunks, False
        self.connection._presence_limiter = self.w._presence_limiter

    async def request_chunks(self, guild_id, *args, nonce, **kwargs):
        await asyncio.sleep(self.rng.choice([0, 0, 20]))  # For the rate limit
        if self.broken:
            raise ConnectionResetError
        if guild_id in self.sent:
            self.old.append((guild_id, self.sent[guild_id]))
        self.sent[guild_id] = nonce, len(self.heard), [dict(self.now)]

    def profile(self):
        n = self.count
        guild = {'identity_guild_id': str(n), 'identity_enabled': True, 'tag': 'T', 'badge': 'c'}
        decoration = {'asset': 'b' * 32, 'sku_id': str(n)}
        values = str(n), f'{n:04}', f'G{n}', f'{n:032}', n, decoration, guild
        return dict(zip(FIELDS, values))

    def user(self, id, data=None):
        return p.user(id, **(data or self.now[id]))

    def change(self, user):
        self.count += 1
        fields = self.rng.sample([*FIELDS], self.rng.randint(1, len(FIELDS)))
        new = self.profile()
        self.now[user] = {**self.now[user], **{field: new[field] for field in fields}}
        for _, _, history in self.sent.values():
            history.append(dict(self.now))
        return fields

    def create(self, guild, *users):
        known = self.w.client.get_guild(guild)
        members = [member(BOT), *({**member(user), 'user': self.user(user)} for user in users)]
        self.w.send('GUILD_CREATE', **p.guild(guild, unavailable=False, members=members, member_count=4))
        if known is not None:
            self.heard += [(user, {*FIELDS}) for user in users]

    def event(self):
        rng, guild, user = self.rng, self.rng.choice(self.guilds), self.rng.choice(self.users)
        fields = self.change(user)
        cached = self.w.client.get_guild(guild)
        if cached is None or rng.random() < 0.3:
            return  # The bot doesn't hear of it
        name = rng.choice(['fields', 'presence', 'GUILD_MEMBER_UPDATE', 'GUILD_MEMBER_ADD'])
        if name == 'presence':
            self.w.send('PRESENCE_UPDATE', **presence(user, guild_id=str(guild)))
        elif name == 'fields':
            if cached.get_member(user) is not None:
                self.heard.append((user, {*fields}))
            new = {field: self.now[user][field] for field in fields}
            self.w.send('PRESENCE_UPDATE', **presence(user, new, guild_id=str(guild)))
        else:
            data = {**member(user), 'user': self.user(user), 'guild_id': str(guild)}
            if name == 'GUILD_MEMBER_ADD':
                self.w.send('GUILD_MEMBER_REMOVE', user=self.user(user), guild_id=str(guild))
            else:
                data.update(avatar=None, banner=None)
            self.w.send(name, **data)
            self.heard.append((user, {*FIELDS}))

    def answer(self):
        if self.old and self.rng.random() < 0.3:
            guild, (nonce, since, history) = self.old.pop()
        elif self.sent:
            guild = self.rng.choice([*self.sent])
            nonce, since, history = self.sent.pop(guild)
        else:
            return
        cached, requests, state = self.w.client.get_guild(guild), self.w.state._chunk_requests, self.rng.choice(history)
        counts = guild in requests and requests[guild].nonce == nonce
        users = {user: self.w.client.get_user(user) for user in self.users}
        expected = {user: users[user] and self.fields(users[user]) for user in self.users}
        for user in cached._unconfirmed if counts else ():
            heard = set().union(*(fields for id, fields in self.heard[since:] if id == user))
            expected[user].update({field: state[user][field] for field in FIELDS if field not in heard})
        members = [member(BOT), *({**member(user), 'user': self.user(user, state[user])} for user in self.users)]
        data = dict(guild_id=str(guild), members=members, chunk_index=0, chunk_count=1, nonce=nonce)
        self.w.send('GUILD_MEMBERS_CHUNK', **data)
        for user, fields in expected.items():
            assert fields is None or self.fields(users[user]) == fields
        return counts and cached.chunked

    @staticmethod
    def fields(user):
        return {field: getattr(user, attribute) for field, (attribute, _) in FIELDS.items()}


@pytest.mark.parametrize('seed', range(20))
@fake_clock
async def test_answers_against_events_in_random_order(seed, caplog):
    """An answer changes a user only in what no event has said since the request for it was sent."""
    caplog.set_level('ERROR')
    rng = random.Random(seed)
    async with world(chunk_guilds_at_startup=True, intents=NO_PRESENCES) as w:
        discord_side, tasks, answered = Discord(w, rng), [], 0
        w.ready(Discord.guilds)
        for guild in Discord.guilds:
            discord_side.create(guild, *Discord.users)
        await asyncio.sleep(10)
        for _ in range(250):
            guild = rng.choice(Discord.guilds)
            what = rng.choice(['event'] * 6 + ['answer'] * 4 + ['outage'] * 3 + 'chunk cancel drop fail removed session clear'.split())
            if what == 'event':
                discord_side.event()
            elif what == 'answer':
                answered += bool(discord_side.answer())
            elif what == 'outage':
                if w.client.get_guild(guild) is not None:
                    w.send('GUILD_DELETE', id=str(guild), unavailable=True)
                discord_side.create(guild, *rng.sample(Discord.users, rng.randint(0, 2)))
            elif what == 'chunk' and w.client.get_guild(guild) is not None:
                tasks.append(asyncio.create_task(w.client.get_guild(guild).chunk()))
            elif what == 'cancel' and tasks:
                rng.choice(tasks).cancel()
            elif what == 'fail':
                discord_side.broken = True
            elif what == 'drop':
                discord_side.connect()
                w.send('RESUMED')
            elif what == 'removed' and w.client.get_guild(guild) is not None:
                w.send('GUILD_DELETE', id=str(guild))
            elif what in ('session', 'clear') and rng.random() < 0.3:
                if what == 'clear':
                    w.client.clear()
                discord_side.connect()
                w.ready(Discord.guilds)
                for guild in Discord.guilds:
                    discord_side.create(guild, *Discord.users)
                await asyncio.sleep(10)
            await asyncio.sleep(rng.choice([0, 0, 1, 31]))
        assert answered > 5
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


# StuckLarge: Guild.large stays as it was in the snapshot


@fake_clock
async def test_large_follows_the_number_of_members():
    async with world() as w:
        w.create([BOT], count=249)
        assert not w.guild.large
        w.send('GUILD_MEMBER_ADD', guild_id=str(GUILD), **member(2))
        assert w.guild.large
        w.send('GUILD_MEMBER_REMOVE', guild_id=str(GUILD), user=p.user(2))
        assert not w.guild.large


@pytest.mark.parametrize('leaves', [False, True])
@pytest.mark.parametrize('when', ['login', 'outage'])
@fake_clock
async def test_incomplete_guild_that_is_no_longer_large_is_loaded(leaves, when):
    """GUILD_CREATE had only some of 250 members, and then one leaves before the library looks."""
    async with world(chunk_guilds_at_startup=True) as w:
        if when == 'outage':
            w.create([BOT])
            await asyncio.sleep(10)
            w.outage()
        w.create([BOT, 2], count=250)
        if leaves:
            w.send('GUILD_MEMBER_REMOVE', guild_id=str(GUILD), user=p.user(3))
        await settle()
        assert len(w.nonces) == 1


@fake_clock
async def test_guild_is_not_loaded_if_the_missing_member_leaves():
    async with world(chunk_guilds_at_startup=True) as w:
        w.create([BOT, 2], count=3)
        w.send('GUILD_MEMBER_REMOVE', guild_id=str(GUILD), user=p.user(3))
        await settle()
        assert w.nonces == [] and w.guild.chunked


@fake_clock
async def test_complete_guild_is_not_loaded():
    """Not even if the library is told to cache nobody."""
    async with world(chunk_guilds_at_startup=True, member_cache_flags=discord.MemberCacheFlags.none()) as w:
        w.create([BOT, 2, 3])
        await asyncio.sleep(10)
        assert w.nonces == [] and w.names()[-1] == 'ready' and not w.guild.chunked


# ReplacedObjects: messages in the cache have a channel or thread that no longer changes


@fake_clock
async def test_outage_keeps_channels_and_threads():
    async with world() as w:
        w.create(channels=[text(), stage_channel()], threads=[thread()])
        channels = [w.client.get_channel(i) for i in (TEXT, STAGE, THREAD)]
        message = w.message(THREAD)
        w.outage()
        w.create(channels=[text(name='new'), stage_channel(name='new')], threads=[thread(name='new', member=thread_member())])
        assert [w.client.get_channel(i) for i in (TEXT, STAGE, THREAD)] == channels
        assert all(w.client.get_channel(c.id) is c and c.name == 'new' for c in channels)
        assert message.channel is w.guild.get_thread(THREAD) and message.channel.me.id == BOT


@fake_clock
async def test_outage_with_another_type_of_channel():
    async with world() as w:
        w.create(channels=[text()])
        w.outage()
        w.create(channels=[text(type=15, available_tags=[])])
        assert isinstance(w.client.get_channel(TEXT), discord.ForumChannel)


@pytest.mark.parametrize('first', ['create', 'members'])
@fake_clock
async def test_bot_is_added_to_a_thread_that_it_sees(first):
    async with world() as w:
        w.create(channels=[text()], threads=[thread()])
        known, message = w.guild.get_thread(THREAD), w.message(THREAD)
        known._add_member(discord.threads.ThreadMember(known, thread_member(2)))
        w.events.clear()
        joined = dict(thread_member(), member=member(BOT), presence=None)
        events = [
            ('THREAD_CREATE', dict(thread(name='new'), guild_id=str(GUILD))),
            ('THREAD_MEMBERS_UPDATE', dict(id=str(THREAD), guild_id=str(GUILD), member_count=2, added_members=[joined])),
        ]
        for name, data in events if first == 'create' else reversed(events):
            w.send(name, **data)
        assert w.guild.get_thread(THREAD) is known is message.channel
        assert known.name == 'new' and known.me.id == BOT and [m.id for m in known.members] == [2]
        assert w.events == [('thread_join', known)]


@pytest.mark.parametrize('channels', [None, [str(TEXT)]])
@fake_clock
async def test_list_of_threads_keeps_those_that_are_known(channels):
    async with world() as w:
        w.create(channels=[text()], threads=[thread()])
        known = w.guild.get_thread(THREAD)
        w.events.clear()
        data = dict(guild_id=str(GUILD), threads=[dict(thread(name='new'), guild_id=str(GUILD))], members=[thread_member()])
        w.send('THREAD_LIST_SYNC', **data, **({'channel_ids': channels} if channels else {}))
        assert w.guild.get_thread(THREAD) is known and known.name == 'new' and w.events == []


# SelfInThread: Thread.me stays when the bot leaves the thread


@pytest.mark.parametrize('how', ['added', 'list'])
@fake_clock
async def test_bot_leaves_a_thread(how):
    async with world() as w:
        w.create(channels=[text()], threads=[thread()])
        if how == 'added':
            joined = dict(thread_member(), member=member(BOT), presence=None)
            w.send('THREAD_MEMBERS_UPDATE', id=str(THREAD), guild_id=str(GUILD), member_count=2, added_members=[joined])
        else:
            w.send('THREAD_LIST_SYNC', guild_id=str(GUILD), threads=[dict(thread(), guild_id='10')], members=[thread_member()])
        known = w.guild.get_thread(THREAD)
        assert known.me.id == BOT
        w.events.clear()
        w.send('THREAD_MEMBERS_UPDATE', id=str(THREAD), guild_id=str(GUILD), member_count=1, removed_member_ids=[str(BOT)])
        assert known.me is None and known.members == [] and w.events == [('thread_remove', known)]


# OldGuild: after a new session of a shard, messages have a partial channel and an author from the old server


@fake_clock
async def test_messages_after_a_new_session_of_a_shard():
    async with world(sharded=True) as w:
        w.create([BOT, 2, 3], channels=[text()])
        mention = dict(p.user(3), member={k: v for k, v in member(3).items() if k != 'user'})
        message = w.message(author=2, mentions=[mention])
        assert type(message.author) is discord.Member
        old = w.guild
        w.ready()
        assert w.guild is not old and w.state._messages[-1] is message and message.guild is w.guild
        w.create([BOT, 2], count=3, channels=[text()])
        assert message.guild is w.guild and message.channel is w.guild.get_channel(TEXT)
        assert message.author is w.guild.get_member(2)
        # The other one isn't loaded yet
        assert [(m.id, m.guild) for m in message.mentions] == [(3, w.guild)] and message.mentions[0] is not old.get_member(3)
        assert old.get_member(3).guild is old and not w.state._waiting_messages


@fake_clock
async def test_message_of_a_deleted_channel_after_a_new_session():
    async with world(sharded=True) as w:
        w.create(channels=[text()])
        message = w.message()
        w.ready()
        w.ready()  # Another one before the guild arrives
        w.create()
        assert isinstance(message.channel, discord.PartialMessageable) and message.author is w.guild.me


@fake_clock
async def test_new_session_forgets_messages_of_guilds_that_are_gone():
    async with world(sharded=True) as w:
        w.create(channels=[text()])
        w.message()
        w.ready()
        w.ready(guilds=[])
        assert not w.state._messages and w.state._messages.maxlen == 1000 and not w.state._waiting_messages


@fake_clock
async def test_messages_do_not_wait_longer_than_they_are_cached():
    """The guild stays unavailable after the new session."""
    async with world(sharded=True, max_messages=2) as w:
        w.create(channels=[text()])
        kept = w.message()  # By the bot
        dropped = weakref.ref(w.message())
        w.ready()
        for _ in range(2):
            w.message()
        w.events.clear()
        gc.collect()
        assert dropped() is None
        w.create(channels=[text()])
        assert kept.channel is w.guild.get_channel(TEXT) and kept.author is w.guild.me


# StageLink: StageInstance.scheduled_event remembers what it was when it was first read


@fake_clock
async def test_event_of_a_stage_is_current():
    async with world() as w:
        w.create(channels=[stage_channel()], stage_instances=[stage(EVENT)])
        instance = w.guild.stage_instances[0]
        assert instance.scheduled_event is None
        w.send('GUILD_SCHEDULED_EVENT_CREATE', **event())
        assert instance.scheduled_event is w.guild.get_scheduled_event(EVENT) is not None
        w.send('STAGE_INSTANCE_UPDATE', **stage())
        assert instance.scheduled_event is None
        w.send('STAGE_INSTANCE_UPDATE', **stage(EVENT))
        w.send('GUILD_SCHEDULED_EVENT_DELETE', **event())
        assert instance.scheduled_event is None


# EmptyVoiceState: somebody who isn't in voice leaves, and then has a voice state


@fake_clock
async def test_leaving_voice_twice():
    async with world() as w:
        w.create([BOT, 2], channels=[stage_channel()])
        known = w.guild.get_member(2)
        for channel in (str(STAGE), None, None, None):
            w.send('VOICE_STATE_UPDATE', **p.voice_state(2, channel_id=channel, guild_id=str(GUILD)))
            assert (known.voice is not None) == (channel is not None)
        assert not w.guild._voice_states
        name, _, before, after = w.events[-1]
        assert name == 'voice_state_update' and before.channel is after.channel is None
