"""Field-table checks, negative cases, wire round trips and the real Discord client."""

import datetime
import json
import os
import sys

import pytest
from hypothesis import given, settings, strategies as st

from fakes import payloads as p

BUILDERS = {
    'user': p.user,
    'guild_member': p.member,
    'role': p.role,
    'channel': p.channel,
    'thread': p.thread,
    'guild_create': p.guild,
    'unavailable_guild': p.unavailable_guild,
    'message_create': p.message,
    'voice_state': p.voice_state,
    'application': p.application,
    'interaction': p.interaction,
}
fuzz = settings(max_examples=1000 if os.getenv('FAKES_LONG') else 40, deadline=None, derandomize=True)


@pytest.mark.parametrize('kind', BUILDERS)
def test_all_fields(kind):
    make = BUILDERS[kind]
    data = make(12)
    p.validate(kind, json.loads(json.dumps(data)))
    fields = p.SCHEMA['objects']['channel' if kind == 'thread' else kind]
    for name, spec in fields.items():
        key = name.rstrip('?')
        if not name.endswith('?'):
            assert key in data
            with pytest.raises(ValueError):
                p.validate(kind, {k: v for k, v in data.items() if k != key})
        changed = dict(data, **{key: None})
        if spec.startswith('?'):
            p.validate(kind, changed)
        else:
            with pytest.raises(ValueError):
                p.validate(kind, changed)
        with pytest.raises(ValueError):
            p.validate(kind, dict(data, **{key: object()}))
    assert data == make('12')
    for value in data.values():
        if isinstance(value, (list, dict)):
            value.clear()
    p.validate(kind, make(12))


@fuzz
@given(st.integers(0, 2**64 - 1), st.text(), st.booleans(), st.integers(0, 2**64 - 1))
def test_overrides_and_wire(snow, text, flag, other):
    u = p.user(other, bot=flag, global_name=text)
    m = p.message(snow, content=text, author=u, mentions=[u], tts=flag, mention_roles=[str(other)])
    expected = p.EPOCH + datetime.timedelta(milliseconds=snow >> 22)
    assert m['timestamp'] == expected.isoformat()
    assert int(p.snowflake(expected)) == (snow >> 22) << 22
    assert json.loads(json.dumps(m)) == m
    assert m['author']['id'] == str(other) and m['content'] == text and m['tts'] == flag
    for make in BUILDERS.values():
        assert make(snow) == make(str(snow))


@fuzz
@given(st.sampled_from(list(BUILDERS)), st.data())
def test_malformed_overrides(kind, draw):
    make = BUILDERS[kind]
    original = make(100)
    key = draw.draw(st.sampled_from(sorted(original.keys() - {'id'})))
    invalid = draw.draw(
        st.one_of(
            st.none(),
            st.text(),
            st.integers(),
            st.booleans(),
            st.lists(st.integers()),
            st.dictionaries(st.text(), st.text()),
        )
    )
    try:
        payload = make(100, **{key: invalid})
    except ValueError:
        return
    assert payload[key] == invalid
    p.validate(kind, json.loads(json.dumps(payload)))


def test_boundaries():
    assert p.snowflake(1420070400) == '0'
    assert p.snowflake(1420070400.001) == str(1 << 22)
    assert p.message(2**64 - 1)['id'] == str(2**64 - 1)
    for bad in (-1, 2**64, '-1', '1e2', True, 1.0, '１２'):
        with pytest.raises(ValueError):
            p.user(bad)
    with pytest.raises(ValueError):
        p.snowflake(1420070399)
    for timestamp in ('2015-01-01T00:00:00.001Z', '2015-01-01', 'invalid', '2015-02-31T00:00:00Z'):
        with pytest.raises(ValueError):
            p.message(0, timestamp=timestamp)
    p.message(0, timestamp='2015-01-01T01:00:00+01:00')


def test_enums_and_nested_fields():
    for kind, make, key in [
        ('user', p.user, 'premium_type'),
        ('channel', p.channel, 'type'),
        ('message', p.message, 'type'),
        ('guild', p.guild, 'verification_level'),
        ('interaction', p.interaction, 'context'),
    ]:
        for value in p.SCHEMA['enums'][kind + '.' + key]:
            make(1, **{key: value})
        with pytest.raises(ValueError):
            make(1, **{key: 99})
    with pytest.raises(ValueError):
        p.thread(1, type=0)
    with pytest.raises(ValueError):
        p.role(1, permissions='invalid')
    with pytest.raises(ValueError):
        p.guild(1, roles=[p.role(2)])
    with pytest.raises(ValueError):
        p.guild(1, voice_states=[p.voice_state(2, guild_id='1')])
    with pytest.raises(ValueError, match='mentions'):
        p.message(1, mentions=[{'id': '1'}])
    with pytest.raises(ValueError):
        p.message(1, author=p.user(1), mention_roles=[1])
    p.validate('emoji', dict(id=None, name='X'))
    p.validate('sticker', dict(id='1', name='s', tags='x', type=2, format_type=1, description=None))
    p.validate('webhook', dict(id='1', type=1, channel_id=None, name=None, avatar=None, application_id=None))
    with pytest.raises(ValueError):
        p.validate('webhook', dict(id='1', type=0, channel_id=None, name=None, avatar=None, application_id=None))
    with pytest.raises(ValueError):
        p.validate('default_reaction', dict(emoji_id=None, emoji_name=None))
    with pytest.raises(ValueError):
        p.validate('forum_tag', dict(id='1', name='tag', moderated=False, emoji_id='1', emoji_name='foo'))


def test_events():
    ready = dict(
        v=10,
        user=p.user(1),
        guilds=[p.unavailable_guild(1)],
        session_id='s',
        resume_gateway_url='wss://example.org',
        application=dict(id='1', flags=0, flags_new='0'),
        shard=[0, 1],
    )
    p.validate('READY', ready)
    for bad in (
        dict(shard=[1]),
        dict(guilds=[{'id': '1', 'unavailable': False}]),
        dict(application={'id': '1', 'flags': 0}),
    ):
        with pytest.raises(ValueError):
            p.validate('READY', {**ready, **bad})
    p.validate('GUILD_CREATE', p.unavailable_guild(1))
    p.validate('GUILD_DELETE', dict(id='1'))
    p.validate('VOICE_SERVER_UPDATE', dict(guild_id='1', token='x', endpoint=None))
    p.validate('VOICE_STATE_UPDATE', p.voice_state(1))
    chunk = dict(guild_id='1', members=[p.member(1)], chunk_index=0, chunk_count=1, nonce='é' * 16)
    p.validate('GUILD_MEMBERS_CHUNK', chunk)
    for bad in (dict(chunk_index=-1), dict(chunk_index=1), dict(nonce='é' * 17), dict(members=chunk['members'] * 1001)):
        with pytest.raises(ValueError):
            p.validate('GUILD_MEMBERS_CHUNK', {**chunk, **bad})


def test_resolved():
    resolved = {
        'users': {'1': p.user(1)},
        'members': {'1': {'roles': [], 'joined_at': None, 'flags': 0}},
        'channels': {'2': {'id': '2', 'type': 0}},
    }
    p.interaction(1, type=3, data=dict(custom_id='x', component_type=2, resolved=resolved))
    p.interaction(1, type=5, data=dict(custom_id='y', components=[]))
    p.interaction(1, type=1)
    for bad in (
        dict(users={}),
        dict(members={'1': p.member(1)}),
        dict(users={'1': p.user(2)}),
        dict(channels={'2': {'type': 11}}),
        dict(channels={'2': {'owner_id': '1'}}),
    ):
        with pytest.raises(ValueError):
            p.validate('resolved_data', {**resolved, **bad})
    with pytest.raises(ValueError):
        p.interaction(1, guild_id='1', user=p.user(2))
    with pytest.raises(ValueError):
        p.interaction(1, member=p.member(1))


@pytest.mark.skipif(sys.version_info < (3, 10), reason='discord.py requires Python 3.10')
def test_real_client():
    import discord

    client = discord.Client(intents=discord.Intents.all())
    state = client._connection

    def wire(data):
        return json.loads(json.dumps(data))

    state.user = discord.ClientUser(state=state, data=wire(p.user(42, bot=True)))
    guild = discord.Guild(state=state, data=wire(p.guild(9, channels=[p.channel(5)], threads=[p.thread(6, parent_id='5')])))
    assert guild.id == 9 and guild.default_role.id == 9
    assert isinstance(guild.get_member(1), discord.Member)
    channel = guild.get_channel(5)
    assert isinstance(channel, discord.TextChannel)
    assert isinstance(guild.get_thread(6), discord.Thread)
    assert discord.Guild(state=state, data=wire(p.unavailable_guild(2))).unavailable
    assert discord.User(state=state, data=wire(p.user(3))).id == 3
    assert discord.Member(state=state, guild=guild, data=wire(p.member(4))).id == 4
    assert discord.Role(state=state, guild=guild, data=wire(p.role(7))).id == 7
    message = discord.Message(state=state, channel=channel, data=wire(p.message(1 << 23, channel_id='5', content='ok')))
    assert message.created_at == p.EPOCH + datetime.timedelta(milliseconds=2) and message.content == 'ok'
    assert discord.VoiceState(data=wire(p.voice_state(3, self_video=True))).self_video
    assert discord.AppInfo(state=state, data=wire(p.application(8))).id == 8
    for payload, actor in [(p.interaction(9), discord.User), (p.interaction(9, guild_id='10'), discord.Member)]:
        interaction = discord.Interaction(state=state, data=wire(payload))
        assert interaction.id == 9 and isinstance(interaction.user, actor)


def test_dispatch_details():
    with pytest.raises(ValueError):
        p.validate('user', dict(p.user(1), extension=True))
    p.validate('user', p.user(1, extension=True, allow_extra=True), allow_extra=True)
    member = p.member(1)
    del member['pending']
    with pytest.raises(ValueError):
        p.guild(1, members=[member])
    with pytest.raises(ValueError):
        p.message(1, member=member)
    with pytest.raises(ValueError):
        p.validate('emoji', dict(id='1', name=None))
    p.validate(
        'reaction',
        dict(
            emoji=dict(id='1', name=None),
            me=False,
            me_burst=False,
            count=1,
            count_details=dict(normal=1, burst=0),
            burst_colors=[],
        ),
    )
    p.validate(
        'interaction_callback_response', dict(interaction=dict(id='1', type=2), resource=dict(type=4, message=p.message(2)))
    )
    with pytest.raises(ValueError):
        p.validate('interaction_callback_resource', dict(type=4, activity_instance=dict(id='a')))
    with pytest.raises(ValueError):
        p.validate('interaction_callback_resource', dict(type=12, message=p.message(1)))


@pytest.mark.skipif(sys.version_info < (3, 10), reason='discord.py requires Python 3.10')
@pytest.mark.xfail(strict=True, raises=KeyError, reason='AppInfo requires owner, optional in Application Structure')
def test_application_without_owner():
    import discord

    client = discord.Client(intents=discord.Intents.none())
    data = p.application(1)
    del data['owner']
    p.validate('application', data)
    assert discord.AppInfo(state=client._connection, data=json.loads(json.dumps(data))).id == 1
