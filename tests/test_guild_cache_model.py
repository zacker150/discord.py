"""Takes every step of the models in specs/guild-cache with the library, and compares the caches after each.

The graphs are those of TLC, with all bugs fixed. specs/guild-cache/graph.py writes them.
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import pathlib

import pytest

import discord
from fakes import payloads as p
from fakes.clock import fake_clock, settle
from test_guild_cache import BOT, EMOJI, EVENT, GUILD, STAGE, TEXT, THREAD
from test_guild_cache import VOICE, NO_PRESENCES, emoji, event, member, presence, stage, stage_channel, text, thread, thread_member, world

WALKS = pathlib.Path(__file__).parents[1] / 'specs/guild-cache/walks'
USER = 2


class Graph:
    def __init__(self, name):
        names, *lines = (json.loads(line) for line in (WALKS / f'{name}.graph').read_text(encoding='utf-8').splitlines())
        tables, rows = lines[: len(names)], lines[len(names) :]
        self.states = [{name: table[n] for name, table, n in zip(names, tables, row)} for row, _ in rows]
        self.steps = [targets for _, targets in rows]

    def tours(self):
        """Paths from the initial state that take every step."""
        came_from, queue = {0: None}, collections.deque([0])
        while queue:
            for target in self.steps[n := queue.popleft()]:
                if target not in came_from:
                    came_from[target] = n
                    queue.append(target)
        left = [set(targets) for targets in self.steps]
        for start in reversed(came_from):  # The farthest first. The way there takes many of the other steps.
            while left[start]:
                path = [start]
                while (before := came_from[path[-1]]) is not None:
                    path.append(before)
                path.reverse()
                while left[path[-1]]:
                    path.append(min(left[path[-1]]))
                    left[path[-2]].discard(path[-1])
                for a, b in zip(path, path[1:]):
                    left[a].discard(b)
                yield path


def once(validate):
    """Checks each payload the first time. The same few come thousands of times."""
    seen = set()

    def check(kind, data, **options):
        key = kind, repr(data), *options.items()
        if key not in seen:
            validate(kind, data, **options)
            seen.add(key)

    return check


class Objects:
    """GuildCache.tla: channels, threads, stages, events, emojis, voice states and messages."""

    options = {}

    def __init__(self, w):
        self.w, self.reply, self.visits = w, None, 0

    def snapshot(self, d):
        def some(condition, *values):
            return list(values) if condition else []

        mine = {'member': thread_member()} if d['me'] else {}
        return dict(
            members=[BOT, USER],
            channels=[stage_channel(), *some(d['chan'] in ('a', 'b'), text(name=d['chan']))],
            threads=some(d['thread'], thread(**mine)),
            guild_scheduled_events=some(d['event'] == 'yes', event()),
            stage_instances=some(d['stage'] != 'no', self.stage(d)),
            emojis=some(d['emoji'], emoji()),
            voice_states=some(d['voice'], p.voice_state(USER, channel_id=str(STAGE))),
        )

    def stage(self, d):
        return stage(EVENT if d['stage'] == 'linked' else None)

    async def start(self, state):
        self.w.create(**self.snapshot(state['d']))

    async def step(self, old, new):
        name, d, w = new['ev'], new['d'], self.w
        here = {'guild_id': str(GUILD)}
        channel, a_thread = {**text(name=d['chan']), **here}, {**thread(), **here}
        members = {'id': str(THREAD), **here, 'member_count': 1}
        joined = {'added_members': [dict(thread_member(), member=member(BOT), presence=None)]}
        self.visits += 1
        end = (
            ('THREAD_DELETE', dict(id=str(THREAD), parent_id=str(TEXT), type=11, **here))
            if self.visits % 2
            else ('THREAD_UPDATE', {**a_thread, 'thread_metadata': {**a_thread['thread_metadata'], 'archived': True}})
        )
        voice = p.voice_state(USER, channel_id=str(STAGE) if d['voice'] else None, member=member(USER), **here)
        events = {
            'ChannelCreate': [('CHANNEL_CREATE', channel)],
            'ChannelRename': [('CHANNEL_UPDATE', channel)],
            'ChannelDelete': [('CHANNEL_DELETE', channel)],
            'ThreadStart': [('THREAD_CREATE', a_thread)],
            'ThreadEnd': [end],
            'SelfJoinsCreateLast': [('THREAD_MEMBERS_UPDATE', {**members, **joined}), ('THREAD_CREATE', a_thread)],
            'SelfJoinsCreateFirst': [('THREAD_CREATE', a_thread), ('THREAD_MEMBERS_UPDATE', {**members, **joined})],
            'SelfLeaves': [('THREAD_MEMBERS_UPDATE', {**members, 'removed_member_ids': [str(BOT)]})],
            'EventCreate': [('GUILD_SCHEDULED_EVENT_CREATE', event())],
            'EventDelete': [('GUILD_SCHEDULED_EVENT_DELETE', event())],
            'StageStart': [('STAGE_INSTANCE_CREATE', self.stage(d))],
            'StageEnd': [('STAGE_INSTANCE_DELETE', self.stage(old['d']))],
            'EmojiChange': [('GUILD_EMOJIS_UPDATE', {**here, 'emojis': [emoji()] if d['emoji'] else []})],
            'VoiceJoin': [('VOICE_STATE_UPDATE', voice)],
            'VoiceLeave': [('VOICE_STATE_UPDATE', voice)],
            'LeftWithoutVoice': [('VOICE_STATE_UPDATE', voice)],
            'ThreadListSync': [
                (
                    'THREAD_LIST_SYNC',
                    {**here, 'threads': [a_thread] if d['thread'] else [], 'members': [thread_member()] if d['me'] else []},
                )
            ],
            'Outage': [('GUILD_DELETE', {'id': str(GUILD), 'unavailable': True})],
            'Kicked': [('GUILD_DELETE', {'id': str(GUILD)})],
        }
        if name in events:
            if old['net'] == 'live' and old['d']['in']:
                for event_name, data in events[name]:
                    w.send(event_name, **data)
        elif name in ('MessageInChannel', 'MessageInThread'):
            w.message(THREAD if name == 'MessageInThread' else TEXT, author=USER)
        elif name == 'ReadLink':
            w.guild.stage_instances[0].scheduled_event
        elif name == 'FetchStart':
            self.reply = p.guild(GUILD, emojis=[emoji()] if d['emoji'] else [])
        elif name == 'FetchReply':
            discord.Guild(data=self.reply, state=w.state)
        elif name == 'Ready':
            w.ready([GUILD] if d['in'] else [])
        elif name in ('GuildCreate', 'Rejoin'):
            data = p.guild(GUILD, **{**self.snapshot(d), 'members': [member(BOT), member(USER)], 'member_count': 2})
            if name == 'Rejoin':
                del data['unavailable']
            w.send('GUILD_CREATE', **data)
        else:
            assert name == 'SessionLost'

    def look(self, state):
        """What the library has, in the words of the model."""
        guild, state = self.w.guild, self.w.state
        c = dict(here=False, chan='no', thread=False, me=False, self=False, event=False, stage='no', link='unread')
        c.update(emoji=False, voice='no')
        if guild is not None:
            channel, a_thread = guild.get_channel(TEXT), guild.get_thread(THREAD)
            c.update(here=True, event=guild.get_scheduled_event(EVENT) is not None, emoji=bool(guild.emojis))
            if channel is not None:
                c['chan'] = channel.name
            if a_thread is not None:
                c.update(thread=True, me=a_thread.me is not None, self=BOT in [m.id for m in a_thread.members])
            for instance in guild.stage_instances:
                c['stage'] = 'linked' if instance.scheduled_event_id else 'alone'
                assert instance.scheduled_event is (c['stage'] == 'linked' and guild.get_scheduled_event(EVENT) or None)
            entry = guild._voice_state_for(USER)
            if entry is not None:
                c['voice'] = 'yes' if entry.channel is guild.get_channel(STAGE) else 'empty'
        msg = dict(at='no', ref='', guild=True, author=True)
        for message in state._messages:
            current = guild and guild._resolve_channel(message.channel.id)
            if current is not None:
                ref = 'cached' if message.channel is current else 'old'
            else:
                ref = 'gone'
            msg = dict(at='thread' if message.channel.id == THREAD else 'channel', ref=ref)
            msg.update(guild=message.guild is guild, author=message.author.guild is guild)
        return dict(c=c, **{'global': self.w.client.get_emoji(EMOJI) is not None}, msg=msg)

    def expected(self, state):
        msg = dict(state['msg'])
        if msg['ref'] in ('left', 'partial'):
            # A thread that was archived and comes back is a new object
            back = msg['ref'] == 'left' and msg['at'] == 'thread' and state['c']['thread']
            msg['ref'] = 'old' if back else 'gone'
        return {name: state[name] for name in ('c', 'global')} | {'msg': msg}


class ShardedObjects(Objects):
    options = {'sharded': True}


class Members:
    """MemberCache.tla, with the presences intent and chunk_guilds_at_startup."""

    presences = True
    options = {'chunk_guilds_at_startup': True}
    everybody = {'b': BOT, 'u': USER, 'v': 3}
    login = 100_000  # Seconds. The library isn't ready before the step in which it looks at the guild.

    def __init__(self, w):
        self.w, self.made, self.tasks = w, None, []
        self.arrived, w.state._add_ready_state = w.state._add_ready_state, self.hold
        self.holds = True

    def hold(self, guild):
        return self.holds or self.arrived(guild)

    async def look_at_guild(self):
        self.arrived(self.w.guild)
        await settle()
        await asyncio.sleep(self.login + 10)  # From now on guilds don't wait for the event "ready"
        self.holds = False

    def member(self, who, state):
        name = f'name {state["name"][who]}'
        return member(self.ids[who], name, roles=['77'] if state['role'][who] else [], avatar=None, banner=None)

    def snapshot(self, s, everybody=False):
        large = len(s['in']) >= 2
        sent = {'b', *s['voice']}
        if self.presences:
            sent |= {*s['online'], *(u for u in s['in'] if s['role'][u])}
        if everybody or self.presences and not large:
            sent = set(s['in'])
        voice = [p.voice_state(self.ids[u], channel_id=str(STAGE)) for u in s['voice']]
        online = [presence(self.ids[u]) for u in s['online']] if self.presences else []
        return dict(
            members=[self.member(u, s) for u in sorted(sent)],
            count=len(s['in']),
            channels=[stage_channel()],
            voice_states=voice,
            presences=online,
        )

    async def start(self, state):
        self.ids = {u: id for u, id in self.everybody.items() if u in state['name']}
        self.w.create(**self.snapshot(state, everybody=True))
        await self.look_at_guild()

    async def step(self, old, new):
        name, w, here = new['ev'], self.w, {'guild_id': str(GUILD)}
        who = [u for u in self.ids if any((u in old[k]) != (u in new[k]) for k in ('in', 'online', 'voice'))] or [
            u for u in self.ids if any(old[k][u] != new[k][u] for k in ('role', 'name'))
        ]
        if name == 'NewRole' or name == 'NewName':
            events = [('GUILD_MEMBER_UPDATE', {**self.member(who[0], new), **here})]
        elif name == 'Join':
            [u] = set(new['in']) - set(old['in'])
            events = [('GUILD_MEMBER_ADD', {**self.member(u, new), **here})]
        elif name == 'Leave':
            [u] = set(old['in']) - set(new['in'])
            events = [('GUILD_MEMBER_REMOVE', {'user': self.member(u, old)['user'], **here})]
        elif name in ('Presence', 'PresenceWithName'):
            [u] = set(old['online']) ^ set(new['online'])
            user = {'username': self.member(u, new)['user']['username']} if name == 'PresenceWithName' else {}
            status = {} if u in new['online'] else {'status': 'offline', 'client_status': {}}
            events = [('PRESENCE_UPDATE', presence(self.ids[u], user, **status))]
        elif name in ('VoiceJoin', 'VoiceLeave'):
            [u] = set(old['voice']) ^ set(new['voice'])
            channel = str(STAGE) if name == 'VoiceJoin' else None
            events = [('VOICE_STATE_UPDATE', p.voice_state(self.ids[u], channel_id=channel, member=self.member(u, new), **here))]
        else:
            return await self.other(name, old, new)
        if old['net'] == 'live':
            for event_name, data in events:
                w.send(event_name, **data)
        await settle()

    async def other(self, name, old, new):
        w = self.w
        if name == 'Outage':
            w.outage()
        elif name == 'Recover':
            w.create(**self.snapshot(new))
            if self.made:  # An old answer means nothing now
                w.answer(*self.made)
                self.made = None
        elif name == 'NewSession':
            self.holds = True
            w.ready()
            w.create(**self.snapshot(new))
            self.made = None
            if not new['look']:
                await self.look_at_guild()
        elif name == 'Look':
            await self.look_at_guild()
        elif name in ('Ask', 'AskCache'):
            self.tasks.append(await w.request(cache=name == 'AskCache'))
        elif name == 'AnswerMade':
            request = w.state._chunk_requests[GUILD]
            while request.nonce not in w.nonces:
                await asyncio.sleep(31)  # Discord takes one request for all members in 30 seconds
            self.made = [self.member(u, new['req']) for u in new['req']['who']], request.nonce
        elif name == 'AnswerArrives':
            w.answer(*self.made)
            self.made = None
        else:
            assert name == 'SessionLost'
        await settle()

    def look(self, state):
        guild, flags = self.w.guild, self.w.state.member_cache_flags
        known = {u: guild.get_member(id) for u, id in self.ids.items() if guild.get_member(id) is not None}
        return dict(
            has=sorted(known),
            crole={u: int(bool(m._roles)) for u, m in known.items()},
            cname={u: int(m.name[-1]) for u, m in known.items()},
            con=sorted(u for u, m in known.items() if m.status is not discord.Status.offline),
            open=sorted(u for u, id in self.ids.items() if id in guild._unconfirmed),
            count=guild.member_count,
            chunked=guild.chunked,
            asks=GUILD in self.w.state._chunk_requests,
            part=guild._members_missing,
        )

    def expected(self, state):
        has = state['has']
        return dict(
            {name: state[name] for name in ('has', 'con', 'open', 'count', 'part')},
            crole={u: state['crole'][u] for u in has},
            cname={u: state['cname'][u] for u in has},
            chunked=state['count'] == len(has) and not state['open'],
            asks=state['req']['on'],
        )


class Offline(Members):
    presences = False
    options = {'intents': NO_PRESENCES}


class VoiceOnly(Members):
    presences = False
    options = {'intents': NO_PRESENCES, 'member_cache_flags': VOICE}


@pytest.mark.parametrize(
    ('name', 'kind'),
    [
        ('WalkGuild', ShardedObjects),
        ('WalkGuildOneShard', Objects),
        ('WalkThread', ShardedObjects),
        ('WalkMembers', Members),
        ('WalkGhosts', Members),
        ('WalkOffline', Offline),
        ('WalkVoiceOnly', VoiceOnly),
    ],
)
@fake_clock
async def test_every_step_of_the_model(name, kind, monkeypatch, caplog):
    caplog.set_level(logging.CRITICAL, 'discord')
    monkeypatch.setattr(p, 'validate', once(p.validate))
    graph = Graph(name)
    taken = set()
    for path in graph.tours():
        async with world(**kind.options, guild_ready_timeout=getattr(kind, 'login', 2)) as w:
            w.state.dispatch = w.client.dispatch = lambda *args: None  # Keeps nothing alive
            walk = kind(w)
            await walk.start(graph.states[0])
            for n, (before, now) in enumerate(zip([None, *path], path)):
                state = graph.states[now]
                if before is not None:
                    await walk.step(graph.states[before], state)
                    taken.add((before, now))
                assert walk.look(state) == walk.expected(state), [graph.states[k]['ev'] for k in path[: n + 1]]
            for task in getattr(walk, 'tasks', ()):
                task.cancel()
    assert len(taken) == sum(map(len, graph.steps))
