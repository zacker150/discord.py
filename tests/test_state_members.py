"""What `Guild.chunk` and the cache have for one member, for every order of the events that say something about them.

The rule: a chunk never replaces a member that the request already has, and never brings back one who left since the
request was sent. The cache keeps a member that it has. A change of a member that no source has given yet is dropped.
"""

from __future__ import annotations

import functools
import itertools

import pytest

import discord
from discord.state import ChunkRequest
from fakes import payloads
from fakes.clock import fake_clock
from fakes.gateway import validate_event
from state_world import World

ID = 2
EVENTS = ('chunk 1', 'chunk 2', 'join', 'update', 'user', 'offline', 'leave', 'second caller', 'reconnect')
VOICE = ('voice', 'voice ends')
SOURCES = EVENTS + VOICE
CHANNEL = '7'


@functools.lru_cache(None)
def user_data(source):
    n = SOURCES.index(source)
    return payloads.user(
        ID,
        username=f'name {n}',
        discriminator=str(n),
        global_name=f'global name {n}',
        avatar=f'avatar {n}',
        public_flags=n,
        avatar_decoration_data={'asset': f'asset {n}', 'sku_id': str(n)},
        primary_guild={'identity_guild_id': str(n), 'identity_enabled': True, 'tag': f'{n}', 'badge': f'{n}'},
    )


@functools.lru_cache(None)
def member_data(source):
    n = SOURCES.index(source)
    return payloads.member(
        ID,
        user=user_data(source),
        nick=f'nick {n}',
        roles=[str(100 + n)],
        joined_at=f'2020-01-01T00:00:{n:02}+00:00',
        premium_since=f'2021-01-01T00:00:{n:02}+00:00',
        communication_disabled_until=f'2022-01-01T00:00:{n:02}+00:00',
        pending=n % 2 == 1,
        avatar=f'member avatar {n}',
        banner=f'banner {n}',
        avatar_decoration_data={'asset': f'member asset {n}', 'sku_id': str(n)},
        flags=n,
    )


@functools.lru_cache(None)
def presence_data(source):
    user = {'id': str(ID)} if source == 'offline' else user_data(source)
    if source == 'offline':
        return {'guild_id': '1', 'user': user, 'status': 'offline', 'client_status': {}, 'activities': []}
    n = SOURCES.index(source)
    return {
        'guild_id': '1',
        'user': user,
        'status': 'idle',
        'client_status': {('desktop', 'mobile', 'web')[n % 3]: 'idle'},
        'activities': [{'name': f'game {n}', 'type': 0, 'created_at': n}],
    }


USER_FIELDS = '_avatar', '_public_flags', '_avatar_decoration_data', '_primary_guild'


def details(m):
    """Every detail of a member that an event can change."""
    return {
        'joined': m.joined_at,
        'member': (
            m.nick,
            list(m._roles),
            m.premium_since,
            m.timed_out_until,
            m.pending,
            m._avatar,
            m._banner,
            m._flags,
            m._avatar_decoration_data,
        ),
        'user': (m.name, m.discriminator, m.global_name, *(getattr(m._user, field) for field in USER_FIELDS)),
        'presence': (
            m.raw_status,
            m.client_status.desktop,
            m.client_status.mobile,
            m.client_status.web,
            [a.name for a in m.activities],
        ),
    }


class Reference:
    """Applies the rule. For the result and for the cache it says where each kind of detail comes from, or None."""

    def __init__(self, flags):
        self.flags = flags
        self.caching = flags.joined
        self.left = False
        self.result = self.cached = None

    def new(self, source, presence='offline'):
        # Members share their user if any members are cached
        other = (self.result or self.cached) if self.flags.joined or self.flags.voice else None
        return {'joined': source, 'member': source, 'user': other['user'] if other else source, 'presence': presence}

    def change(self, **sources):
        for member in (self.result, self.cached):
            if member is not None:
                member.update(sources)

    def fill_cache(self):
        if self.caching and self.cached is None and self.result is not None:
            self.cached = dict(self.result)

    def apply(self, event):
        if event in ('chunk 1', 'chunk 2'):
            if self.result is None and not self.left:
                self.result = self.new(event, event)
            self.fill_cache()
        elif event == 'join':  # If the member is cached, the event is ignored except that the result has them
            self.left = False
            self.result = dict(self.cached) if self.cached else {**self.new(event), 'user': event}
            self.fill_cache()
        elif event == 'update':
            self.change(member=event, user=event)
            if self.flags.joined and self.cached is None:
                self.cached = self.new(event)
        elif event == 'user':
            self.change(user=event, presence=event)
        elif event == 'offline':
            self.change(presence=event)
        elif event == 'leave':
            self.left = True
            self.result = self.cached = None
        elif event == 'second caller':
            self.caching = True
            self.fill_cache()
        elif event == 'reconnect':  # Discord makes the new answer after all of these events
            self.left = False
            self.result = None
        elif event == 'voice':
            self.cached = self.cached or self.new(event)
        elif event == 'voice ends':
            self.cached = None


@functools.lru_cache(None)
def packet(event):
    """The name and data of an event, checked as the gateway checks what it sends."""
    data = {'guild_id': '1'}
    if event in ('chunk 1', 'chunk 2'):
        name = 'GUILD_MEMBERS_CHUNK'
        data.update(members=[member_data(event)], presences=[presence_data(event)])
        data.update(chunk_index=int(event[-1]) - 1, chunk_count=3)
    elif event in ('join', 'update'):
        name = 'GUILD_MEMBER_ADD' if event == 'join' else 'GUILD_MEMBER_UPDATE'
        data.update(member_data(event))
    elif event in ('user', 'offline'):
        name, data = 'PRESENCE_UPDATE', presence_data(event)
    elif event == 'leave':
        name = 'GUILD_MEMBER_REMOVE'
        data.update(user=user_data(event))
    else:
        name, channel = 'VOICE_STATE_UPDATE', CHANNEL if event == 'voice' else None
        data = payloads.voice_state(ID, guild_id='1', channel_id=channel, member=member_data(event))
    validate_event(name, data)
    return name, data


def send(state, event):
    """What Discord or a caller does. It takes no turn of the event loop, so that all orders take only seconds."""
    request = state._chunk_requests[1]
    if event == 'second caller':  # Guild.chunk(cache=True)
        request.enable_cache()
    elif event == 'reconnect':  # The request is sent again
        request.start_over(request.ws)
    else:
        name, data = packet(event)
        if name == 'GUILD_MEMBERS_CHUNK':
            data = {**data, 'nonce': request.nonce}
        state.parsers[name](data)


@pytest.mark.parametrize(
    ('flags', 'events', 'length'),
    [
        (discord.MemberCacheFlags.none(), EVENTS, 5),
        (discord.MemberCacheFlags(joined=False), SOURCES, 4),
        (discord.MemberCacheFlags(voice=False), EVENTS, 4),
    ],
    ids=['none', 'voice', 'joined'],
)
@fake_clock
async def test_every_order(flags, events, length):
    """The result of Guild.chunk() and the cache after every order of up to `length` events, compared with the rule."""
    wrong = []
    async with World(1, member_cache_flags=flags, chunk_guilds_at_startup=False) as w:
        await w.log_in(channels=[payloads.channel(CHANNEL, type=2, bitrate=64000, user_limit=0)])
        state, guild = w.state, w.client.get_guild(1)
        state.dispatch = lambda *args: None
        samples = {}
        for source in SOURCES:
            sample = discord.Member(data=member_data(source), guild=guild, state=state)
            sample._presence_update(discord.RawPresenceUpdateEvent(data=presence_data(source), state=state), ())
            samples[source] = details(sample)
            del sample

        previous = ()
        for order in itertools.permutations(events, length):
            reference = Reference(flags)
            state._chunk_requests[1] = request = ChunkRequest(1, 0, w.client.loop, state._get_guild, cache=flags.joined)
            for n, event in enumerate(order, 1):
                reference.apply(event)
                send(state, event)
                if order[:n] == previous[:n]:
                    continue  # These events are checked already
                members = {'result': request.buffer.get(ID), 'cached': guild.get_member(ID)}
                for name, member in members.items():
                    sources = getattr(reference, name)
                    expected = sources and {kind: samples[source][kind] for kind, source in sources.items()}
                    if (member and details(member)) != expected:
                        wrong.append((order[:n], name, sources and dict(sources)))
                del members, member
            previous = order

            # Nothing of this member may stay for the next order
            send(state, 'leave')
            guild._voice_states.clear()
            del state._chunk_requests[1], request
    assert wrong[:5] == [], f'{len(wrong)} orders'
