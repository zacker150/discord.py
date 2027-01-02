"""`guild.me` of a server that arrives has the presence of the bot.

Discord sends the bot at most the one of its login, in GUILD_CREATE and with the presences intent, see
specs/discord-behaviour.md. So the library remembers it. The rule is CacheIsRight in specs/gateway-limiter/PresenceLimiter.tla.
"""

from __future__ import annotations

import asyncio
import random
from unittest import mock

import pytest

import discord
from fakes import payloads
from fakes.clock import fake_clock, settle
from state_world import BOT, World, guild, member
from test_presence_limit import OTHER, both_clients, change, fill, seen

ONLINE, IDLE, DND = discord.Status.online, discord.Status.idle, discord.Status.dnd
OFFLINE, INVISIBLE = discord.Status.offline, discord.Status.invisible
CHESS, GO = discord.Game('chess'), discord.Game('go')
NOTHING = (ONLINE, ())  # After a login without a presence


def shows(w, id=1):
    me = w.client.get_guild(id).me
    return me.status, me.activities


@both_clients
@fake_clock
async def test_change_before_the_server_arrives(shards):
    """As in on_connect. This was never recorded."""
    async with World(1, shards=shards) as w:
        await w.client.change_presence(activity=CHESS, status=IDLE)
        assert w.client.get_guild(1).me is None
        await w.up(1)
        assert shows(w) == (IDLE, (CHESS,))


@both_clients
@fake_clock
async def test_server_that_the_bot_joins(shards):
    """The event for it comes after that."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        await w.client.change_presence(activity=CHESS, status=IDLE)
        events = []

        @w.client.event
        async def on_guild_join(guild):
            events.append((guild.me.status, guild.me.activities))

        await w.join(2)
        assert events == [(IDLE, (CHESS,))]


@both_clients
@pytest.mark.parametrize('during', [False, True])
@fake_clock
async def test_server_that_is_available_again(shards, during):
    async with World(1, shards=shards) as w:
        await w.log_in()
        if not during:
            await w.client.change_presence(activity=CHESS, status=IDLE)
        await w.down(1)
        if during:
            await w.client.change_presence(activity=CHESS, status=IDLE)
        before = w.client.get_guild(1).me
        await w.up(1)
        assert w.client.get_guild(1).me is not before
        assert shows(w) == (IDLE, (CHESS,))


@both_clients
@fake_clock
async def test_server_that_is_available_again_without_the_bot_in_it(shards):
    """Discord says that members are missing. The library keeps those that it knows, without their presence."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        await w.client.change_presence(activity=CHESS, status=IDLE)
        await w.down(1)
        w.gateway.available(payloads.guild(1, member_count=3, members=[member(1)]))
        await w.flush()
        assert shows(w) == (IDLE, (CHESS,))


@both_clients
@pytest.mark.parametrize('flags', ['all', 'voice', 'none'])
@fake_clock
async def test_without_a_member_cache(shards, flags):
    """The bot itself is always in it."""
    intents = discord.Intents(guilds=True, voice_states=True)
    flags = discord.MemberCacheFlags(voice=True) if flags == 'voice' else getattr(discord.MemberCacheFlags, flags)()
    if flags.joined:
        intents.members = True
    async with World(1, shards=shards, intents=intents, member_cache_flags=flags) as w:
        await w.client.change_presence(activity=CHESS, status=IDLE)
        await w.log_in()
        await w.join(2)
        await w.down(1)
        await w.up(1)
        assert shows(w, 1) == shows(w, 2) == (IDLE, (CHESS,))


@both_clients
@fake_clock
async def test_presence_in_the_server_is_older(shards):
    """With the presences intent it has the one of the login."""
    async with World(1, shards=shards) as w:
        await w.client.change_presence(activity=CHESS, status=IDLE)
        playing = {**GO.to_dict(), 'created_at': 0}
        old = {'user': {'id': str(BOT)}, 'guild_id': '1', 'status': 'dnd', 'activities': [playing], 'client_status': {}}
        await w.up(1, presences=[old])
        assert shows(w) == (IDLE, (CHESS,))


@pytest.mark.parametrize('shards', [None, {}, {'shard_count': 2}])
def test_client_without_a_connection(shards):
    """Tests of bots give it events. Nothing has a presence then."""
    cls = discord.Client if shards is None else discord.AutoShardedClient
    client = cls(intents=discord.Intents.all(), **shards or {})
    client._connection.user = discord.ClientUser(state=client._connection, data=payloads.user(BOT, bot=True))
    client._connection.parse_guild_create(guild(1))
    me = client.get_guild(1).me
    assert (me.status, me.activities) == (OFFLINE, ())
    interaction = discord.Interaction(data=payloads.interaction(5, guild_id='2'), state=client._connection)
    assert interaction.guild.me.status is OFFLINE


@both_clients
@pytest.mark.parametrize('changed', [False, True])
@fake_clock
async def test_interaction_before_the_server_arrives(shards, changed):
    """guild.me is made from Client.user until then."""
    async with World(1, shards=shards, activity=GO, status=DND) as w:
        if changed:
            await w.client.change_presence(activity=CHESS, status=IDLE)
        for id in (1, 2):  # The library knows nothing of the second one
            interaction = discord.Interaction(data=payloads.interaction(5, guild_id=str(id)), state=w.state)
            me = interaction.guild.me
            assert (me.status, me.activities) == ((IDLE, (CHESS,)) if changed else (DND, (GO,)))
        assert interaction.guild.unavailable and w.client.get_guild(2) is None
        await w.client.change_presence()
        assert shows(w) == NOTHING


# The presence of the login

CUSTOM = discord.CustomActivity('thinking')
LOGINS = {
    'nothing': ({}, NOTHING),
    'activity': ({'activity': CHESS}, (ONLINE, (CHESS,))),
    'status': ({'status': DND}, (DND, ())),
    'both': ({'activity': CHESS, 'status': DND}, (DND, (CHESS,))),
    'custom': ({'activity': CUSTOM}, (ONLINE, (CUSTOM,))),
    'offline': ({'status': OFFLINE}, (OFFLINE, ())),
    'invisible': ({'status': INVISIBLE}, (INVISIBLE, ())),  # As after change_presence()
}


class Chess(discord.BaseActivity):
    """Discord gets a name, but create_activity() makes an Activity of it."""

    def to_dict(self):
        return {'type': 0, 'name': 'chess', 'state': 'white'}


class Nothing(discord.BaseActivity):
    """Discord refuses it, as it has no name."""

    def to_dict(self):
        return {'type': 0}


PLAYING, STREAMING = discord.ActivityType.playing, discord.ActivityType.streaming


@both_clients
@pytest.mark.parametrize('login', LOGINS)
@fake_clock
async def test_presence_of_the_login(shards, login):
    options, expected = LOGINS[login]
    async with World(1, shards=shards, **options) as w:
        identify = w.wire().conn.data(2)[0].get('presence')
        if 'activity' in options:
            assert identify['game'] == options['activity'].to_dict()
        await w.log_in()
        await w.join(2)
        await w.down(1)
        await w.up(1)
        assert shows(w, 1) == shows(w, 2) == expected
        await w.client.change_presence()
        await w.join(3)
        assert [shows(w, i) for i in (1, 2, 3)] == [NOTHING] * 3


@both_clients
@pytest.mark.parametrize('later', [False, True])
@pytest.mark.parametrize(
    'activity',
    [Chess(), discord.Activity(type=PLAYING, name='chess', state='white', details='endgame'), CUSTOM, CHESS],
    ids=['own class', 'details', 'custom', 'game'],
)
@fake_clock
async def test_activity_is_the_one_that_the_bot_gave(shards, later, activity):
    """What can be made again from the data for Discord has less, for example no details of a game."""
    async with World(1, shards=shards, **({} if later else {'activity': activity})) as w:
        await w.log_in()
        if later:
            w.client.activity = activity
            await w.new_session()
            await w.up(1)
        await w.join(2)
        assert w.client.get_guild(1).me.activity is w.client.get_guild(2).me.activity is activity
        w.client.activity = None
        await w.new_session()
        await w.up(1)
        assert shows(w) == NOTHING


@both_clients
@pytest.mark.parametrize(
    'activity', [discord.Activity(type=PLAYING, state='x'), discord.Activity(type=STREAMING, url='x'), Nothing()]
)
@fake_clock
async def test_login_goes_out_with_any_activity(shards, activity):
    """What Discord makes of an activity without a name is up to Discord."""
    w = World(1, shards=shards, activity=activity)
    sent = []
    send = discord.gateway.DiscordWebSocket.send_as_json

    async def record(ws, data):
        if data['op'] != 2:
            return await send(ws, data)
        sent.append(data['d']['presence']['game'])
        data['d']['presence']['game'] = CHESS.to_dict()  # The fake refuses the other one
        await send(ws, data)

    async def log_in():
        async with w:
            await w.up(1)
            assert sent == [activity.to_dict()]
            assert w.client.get_guild(1).me.activity is activity

    with mock.patch.object(discord.gateway.DiscordWebSocket, 'send_as_json', record):
        await asyncio.wait_for(log_in(), 60)  # A sharded client tries again after an error


@both_clients
@fake_clock
async def test_next_login_gets_another_presence(shards):
    """Client.activity and Client.status are for the next login. Until then the bot has the old one."""
    async with World(1, shards=shards, activity=CHESS, status=IDLE) as w:
        await w.log_in()
        w.client.activity, w.client.status = GO, DND
        await w.join(2)
        assert shows(w, 2) == (IDLE, (CHESS,))
        await w.new_session()
        await w.up(1, 2)
        assert shows(w, 1) == shows(w, 2) == (DND, (GO,))


@both_clients
@pytest.mark.parametrize('how', ['new session', 'reopened'])
@fake_clock
async def test_new_session_begins_with_the_presence_of_the_login(shards, how):
    async with World(1, shards=shards, activity=GO) as w:
        await w.log_in()
        await w.client.change_presence(activity=CHESS, status=IDLE)
        await (w.new_session() if how == 'new session' else w.reopen())
        await w.up(1)
        assert shows(w) == (ONLINE, (GO,))


@both_clients
@pytest.mark.parametrize('failed_login', [False, True])
@fake_clock
async def test_resumed_session_keeps_its_presence(shards, failed_login):
    """Also if the library first asked for a new session, and didn't get it."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        await w.client.change_presence(activity=CHESS, status=IDLE)
        await w.reconnect(failed_login=failed_login)
        await w.join(2)
        assert shows(w, 1) == shows(w, 2) == (IDLE, (CHESS,))


# Which change it is


@both_clients
@pytest.mark.parametrize('status', list(discord.Status))
@fake_clock
async def test_same_status_in_every_server(shards, status):
    """It doesn't matter which came first, the change or the server."""
    async with World(1, shards=shards) as w:
        await w.log_in()
        await w.client.change_presence(status=status)
        await w.join(2)
        assert shows(w, 1) == shows(w, 2) == (status, ())
        sent = w.wire().conn.data(3)[-1]['status']
        assert sent == ('invisible' if status is OFFLINE else str(status))


def slow_sends(w):
    """Discord gets each change at once, but its send returns only when the event is set."""
    release = asyncio.Event()

    async def intercept(wire):
        if wire.conn.received[-1]['op'] == 3:
            await release.wait()

    w.behave(intercept=intercept)
    return release


@both_clients
@pytest.mark.parametrize('waited', [False, True])
@pytest.mark.parametrize('cancelled', [False, True])
@fake_clock
async def test_server_arrives_during_a_send(shards, waited, cancelled):
    """Nobody knows yet whether it gets through. After that the call is over, and every server shows it.

    If the call was cancelled, nobody hears of it. Then every server has the old one.
    """
    async with World(1, shards=shards) as w:
        await fill(w, 5 if waited else 1)
        last = (ONLINE, (discord.Game('fill 4' if waited else 'fill 0'),))
        release = slow_sends(w)
        call = await change(w, 'chess')
        if waited:
            await asyncio.sleep(21)
        assert seen(w) == 'chess'
        await w.up(1)
        assert not call.done() and shows(w) == last
        if cancelled:
            call.cancel()
            await settle()
        release.set()
        await asyncio.wait([call])
        await w.join(2)
        assert shows(w, 1) == shows(w, 2) == (last if cancelled else (ONLINE, (CHESS,)))


@both_clients
@fake_clock
async def test_server_arrives_while_a_change_waits_for_room(shards):
    async with World(1, shards=shards) as w:
        await fill(w)
        call = await change(w, 'chess')
        await w.up(1)
        assert not call.done() and shows(w) == (ONLINE, (discord.Game('fill 4'),))
        await call
        assert shows(w) == (ONLINE, (CHESS,))


@both_clients
@fake_clock
async def test_overtaken_change(shards):
    """The earlier call returns last."""
    async with World(1, shards=shards) as w:
        release = slow_sends(w)
        first = await change(w, 'go')
        w.behave(intercept=None)
        await (await change(w, 'chess'))
        release.set()
        await first
        await w.up(1)
        assert shows(w) == (ONLINE, (CHESS,))


@both_clients
@pytest.mark.parametrize('held', [False, True])
@fake_clock
async def test_send_of_the_old_session_ends_during_the_login(shards, held):
    """The new session hasn't got that change, also if the send ends between IDENTIFY and READY."""
    async with World(1, shards=shards, activity=GO) as w:
        await w.log_in()
        release = slow_sends(w)
        last = await change(w, 'chess')
        w.next(hold={'READY'} if held else set())
        logins, wires = w.seen['connect'], len(w.server.wires)
        w.wire().conn.close(4009)  # The session is over
        await w.server.flush()
        await w.until(lambda: len(w.server.wires) > wires and w.server.wires[-1].conn.session)
        await settle()
        assert not last.done() and w.seen['connect'] == logins + (not held)
        release.set()
        await last
        if held:
            await w.server.wires[-1].release()
            await w.until(lambda: w.seen['connect'] > logins)
        await w.up(1)
        assert shows(w) == (ONLINE, (GO,))


@fake_clock
async def test_each_shard_has_its_own():
    async with World(1, OTHER, shards=2, activity=GO) as w:
        await w.client.change_presence(activity=CHESS, status=IDLE, shard_id=1)
        await w.log_in()
        assert (shows(w, 1), shows(w, OTHER)) == ((ONLINE, (GO,)), (IDLE, (CHESS,)))
        await w.new_session(1)
        await w.up(OTHER)
        assert shows(w, OTHER) == (ONLINE, (GO,))


# A new object for guild.me


@both_clients
@pytest.mark.parametrize('how', ['all members', 'some members', 'cached later'])
@fake_clock
async def test_members_replace_the_bot(shards, how):
    """An answer with members only replaces one of whom the library doesn't know since when they are there."""
    async with World(1, shards=shards, intents=discord.Intents(guilds=True, members=True)) as w:
        await w.client.change_presence(activity=CHESS, status=IDLE)
        bot = {**member(BOT), 'joined_at': None}
        w.gateway.available(payloads.guild(1, member_count=4, large=True, members=[bot]))
        if how == 'cached later':
            w.state.member_cache_flags.joined = False
        await w.flush()
        before = w.client.get_guild(1).me
        if how == 'some members':
            call = asyncio.create_task(w.client.get_guild(1).query_members(user_ids=[BOT], cache=True))
        else:
            call = w.chunk(cache=how == 'all members')
        await settle()
        request = w.requests()[-1]
        if how == 'cached later':
            await w.answer(request, [1, BOT], 0, 2)
            assert w.client.get_guild(1).me is before
            call = w.chunk(cache=True)
            await settle()
            assert w.client.get_guild(1).me is not before
            await w.answer(request, [2, 3], 1, 2)
        else:
            await w.answer(request, [1, BOT, 2, 3])
        await call
        assert w.client.get_guild(1).me is not before
        assert shows(w) == (IDLE, (CHESS,))


@both_clients
@fake_clock
async def test_members_keep_the_bot(shards):
    async with World(shards=shards) as w:
        await w.join(1, members=300)
        await w.client.change_presence(activity=CHESS, status=IDLE)
        before = w.client.get_guild(1).me
        await w.answer(w.requests()[-1], [BOT, 1, 2, 3])
        assert w.client.get_guild(1).me is before and shows(w) == (IDLE, (CHESS,))


@both_clients
@pytest.mark.parametrize('seed', range(40))
@fake_clock
async def test_random_arrivals(shards, seed):
    """Servers come, go and have outages while the presence changes. Each guild.me has the presence that others see."""
    rng = random.Random(seed)
    async with World(1, 2, shards=shards, activity=GO) as w:
        calls = []
        for i in range(120):
            known, what = list(map(int, w.gateway.guilds)), rng.random()
            there = [id for id in known if (g := w.client.get_guild(id)) and not g.unavailable and g.me]
            if what < 0.35:
                calls.append(await change(w, i))
            elif what < 0.45 and (running := [c for c in calls if not c.done()]):
                rng.choice(running).cancel()
            elif what < 0.55:
                await w.join(100 + i)
            elif what < 0.6 and len(there) > 1:
                await w.gone(rng.choice(there))
            elif what < 0.7 and there:
                await w.down(rng.choice(there))
            elif what < 0.8 and (away := [id for id in known if id not in there]):
                await w.up(rng.choice(away))
            elif what < 0.83:
                await w.reconnect(failed_login=what < 0.81)
            elif what < 0.86:
                await w.new_session()
            else:
                await asyncio.sleep(rng.choice([0, 0.5, 6]))
            await settle()
            name = seen(w)
            expected = (ONLINE, (GO if name is None else discord.Game(name),))
            shown = {g.id: shows(w, g.id) for g in w.client.guilds if g.me}
            assert shown == dict.fromkeys(shown, expected)
        assert len(calls) > 20
        for call in calls:
            call.cancel()
