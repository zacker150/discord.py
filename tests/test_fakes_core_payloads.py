"""Field-table checks, negative cases, wire round trips and the real Discord client."""

import datetime
from decimal import Inexact, localcontext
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
        if key == 'referenced_message':
            changed.update(type=19, message_reference=dict(message_id='2', channel_id='1'))
        if spec.startswith('?'):
            p.validate(kind, changed)
        else:
            with pytest.raises(ValueError):
                p.validate(kind, changed)
        with pytest.raises(ValueError):
            p.validate(kind, dict(data, **{key: object()}))
    for key, value in data.items():
        if type(value) in (str, int, bool):
            with pytest.raises(ValueError):
                p.validate(kind, dict(data, **{key: []}))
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
            fields = {key: value}
            if kind == 'message' and value in (12, 18, 19, 21, 46):
                fields['message_reference'] = dict(message_id='3', channel_id='2' if value == 21 else '1', guild_id='4')
            if kind == 'interaction' and value == 0:
                fields['guild_id'] = '9'
            make(1, **fields)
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
        dict(shard=[0, False]),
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
        dict(channels={'2': {'id': '2', 'type': 11}}),
        dict(channels={'2': {'id': '2', 'type': 0, 'owner_id': '1'}}),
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


def test_wire_rules():
    assert p.guild(7)['owner_id'] == '1'
    assert p.message(1, guild_id='7')['guild_id'] == '7'
    assert p.member(1, nick='ok')['nick'] == 'ok'
    assert p.thread(1, type=12)['type'] == 12
    assert p.snowflake(1420070400.0009997) == '0'
    padded = '0' * 5000 + '1'
    assert p.message(padded)['id'] == padded
    with pytest.raises(ValueError):
        p.message(1, timestamp='2015-01-01T00:00:00.000Z', components=[{'x': float('nan')}])
    for digits in ('0', '00', '0000', '0000000'):
        p.message(0, timestamp='2015-01-01T00:00:00.' + digits + 'Z')
    for timestamp in ('2015-01-01T00:00:00', '20150101T000000Z', '2015-01-01T00:00:00+00:60'):
        with pytest.raises(ValueError):
            p.message(0, timestamp=timestamp)
    with pytest.raises(ValueError):
        p.message(0, edited_timestamp='2015-01-01T00:00:00')
    with pytest.raises(ValueError):
        p.interaction(1, version=2)
    with pytest.raises(ValueError):
        p.interaction(1, app_permissions='x')
    with pytest.raises(ValueError):
        p.role(1, tags={'premium_subscriber': True})
    with pytest.raises(ValueError):
        p.channel(1, permission_overwrites=[dict(id='1', type=2, allow='0', deny='0')])
    with pytest.raises(ValueError):
        p.message(1, interaction_metadata={})
    with pytest.raises(ValueError):
        p.validate(
            'resolved',
            {'members': {'bad': dict(roles=[], joined_at=None, flags=0)}, 'users': {'bad': dict(p.user(1), id='bad')}},
        )
    with pytest.raises(ValueError):
        p.validate('resolved', {'messages': {'bad': {'content': 'x'}}})
    with pytest.raises(ValueError):
        p.message(1, components=[{'x': object()}])


def test_message_events():
    for t in (19, 21, 23):
        ref = dict(message_id='3', channel_id='2' if t == 21 else '1', guild_id='9')
        p.message(1, type=t, message_reference=ref, referenced_message=None)
    p.validate('message', p.message(1, channel_type=0))
    p.message(1, mentions=[dict(p.user(2), member={'nick': 'ok'})])
    p.message(1, flags=64, webhook_id='1')
    forward = dict(type=1, message_id='3', channel_id='2')
    p.message(1, message_reference=forward, message_snapshots=[dict(message=dict(content='ok'))])
    p.message(1, thread=p.thread(2))
    for bad in (
        dict(channel_type=99),
        dict(mentions=[dict(p.user(2), member=False)]),
        dict(mentions=[dict(p.user(2), member={'roles': [1]})]),
        dict(mentions=[dict(p.user(2), member=p.member(2))]),
        dict(guild_id='1', flags=64),
        dict(member={}, flags=64),
        dict(member={}, webhook_id='1'),
        dict(referenced_message=None, message_reference=dict(message_id='3', channel_id='2')),
        dict(message_reference=forward, message_snapshots=[dict(message=dict(author=p.user(1)))]),
        dict(message_reference=forward, message_snapshots=[dict(message={})] * 2),
        dict(message_reference={'message_id': '1'}),
        dict(thread=p.channel(1)),
    ):
        with pytest.raises(ValueError):
            p.message(1, **bad)
    with pytest.raises(ValueError):
        p.validate('thread', p.channel(1))
    with pytest.raises(ValueError):
        p.guild(1, threads=[p.channel(2)])


def test_time_grammar():
    with localcontext() as ctx:
        ctx.prec = 8
        assert int(p.snowflake(1700000000.123456)) >> 22 == 279929600123
        ctx.traps[Inexact] = True
        assert p.snowflake(1420070400.001) == str(1 << 22)
    p.member(1, joined_at='2015-01-01T23:59:59.9999999-23:59')
    for time in ('24:00:00Z', '24:00:00.000+00:00', '23:60:00Z', '23:59:60Z', '00:00:00+24:00'):
        with pytest.raises(ValueError):
            p.member(1, joined_at='2015-01-01T' + time)


def test_attribution():
    reply = dict(message_id='3', channel_id='1', guild_id='9')
    starter = dict(reply, channel_id='2')
    forward = dict(type=1, channel_id='2', message_id='3')
    snapshots = [dict(message=dict(type=19, content='copy'))]
    p.message(1, type=19, guild_id='9', message_reference=reply, referenced_message=p.message(3))
    p.message(1, type=21, message_reference=starter, referenced_message=p.message(3, channel_id='2'))
    p.message(1, type=23)  # User command without a target message
    p.message(1, message_reference=forward, message_snapshots=snapshots)
    for bad in (
        dict(type=19),
        dict(type=19, message_reference=starter),
        dict(type=19, guild_id='8', message_reference=reply),
        dict(type=19, message_reference=reply, referenced_message=p.message(4)),
        dict(type=19, message_reference={'channel_id': '1'}),
        dict(type=21),
        dict(type=21, message_reference=reply),
        dict(type=21, message_reference=starter, content='bad'),
        dict(type=21, message_reference=starter, embeds=[{}]),
        dict(type=21, message_reference=dict(channel_id='2', message_id='3')),
        dict(message_reference=forward),
        dict(message_reference=dict(type=1, channel_id='2'), message_snapshots=snapshots),
        dict(message_snapshots=snapshots),
        dict(message_reference=reply, message_snapshots=snapshots),
        dict(message_reference=forward, message_snapshots=[dict(message=dict(type=21))]),
    ):
        with pytest.raises(ValueError):
            p.message(1, **bad)


def test_incoming_context():
    for kind in ('message', 'MESSAGE_CREATE'):
        p.validate(kind, dict(p.message(1), mentions=[dict(p.user(2), member={'nick': 'x'})]))
        with pytest.raises(ValueError):
            p.validate(kind, dict(p.message(1), mentions=[dict(p.user(2), member=False)]))
    without_user = p.member(1, permissions='0')
    del without_user['user'], without_user['pending']
    for bad in (dict(guild_id='9', context=1), dict(context=0), dict(guild_id='9', member=without_user)):
        with pytest.raises(ValueError):
            p.interaction(1, **bad)
    partial = dict(roles=[], joined_at='2021-02-12T18:25:07.972000+00:00', permissions='246997699136')
    p.validate('resolved', dict(users={'1': p.user(1)}, members={'1': partial}))
    with pytest.raises(ValueError):
        p.validate('resolved', dict(users={'1': p.user(1)}, members={'1': dict(partial, flags=False)}))
    offline = dict(user={'id': '1'}, guild_id='1', status='offline', client_status={}, activities=[])
    p.validate('presence_update', offline)
    with pytest.raises(ValueError):
        p.validate('presence_update', dict(offline, client_status={'web': 'online'}))
    archived = p.thread(2, thread_metadata=dict(p.thread(2)['thread_metadata'], archived=True))
    with pytest.raises(ValueError):
        p.guild(1, threads=[archived])


def test_nested_wire_types():
    p.validate('activity', dict(type=0, created_at=0, name='Game', buttons=['Play']))
    with pytest.raises(ValueError):
        p.message(1, sticker_items=[dict(id='2', name='a', format_type=999)])
    with pytest.raises(ValueError):
        p.validate('VOICE_SERVER_UPDATE', dict(guild_id='1', token='x', endpoint=42))
    with pytest.raises(ValueError):
        p.application(1, flags_new='')
    with pytest.raises(ValueError):
        p.interaction(1, authorizing_integration_owners={'1': 'bad'})
    with pytest.raises(ValueError):
        p.message(1, embeds=[dict(fields=[0])])
    with pytest.raises(ValueError):
        p.thread(1, thread_metadata=dict(p.thread(1)['thread_metadata'], auto_archive_duration=2))
    with pytest.raises(ValueError):
        p.application(1, integration_types_config={'0': 0})


def test_incoming_activity_and_colors():
    activity = dict(name='N', type=0, created_at=0, buttons=['Play', 'More'])
    presence = dict(user={'id': '1'}, guild_id='1', status='online', client_status={}, activities=[activity])
    p.validate('presence_update', presence)
    for bad in (
        dict(status='bad'),
        dict(client_status=dict(web='offline')),
        dict(activities=[dict(activity, buttons=['a'] * 3)]),
        dict(activities=[dict(activity, buttons=[dict(label='a', url='https://example.com')])]),
    ):
        with pytest.raises(ValueError):
            p.validate('presence_update', {**presence, **bad})
    assert p.role(1, color=4)['colors']['primary_color'] == 4
    with pytest.raises(ValueError):
        p.validate('role', dict(p.role(1), color=4))
    gradient = p.role(1, colors=dict(primary_color=1, secondary_color=2, tertiary_color=None))
    p.guild(1, roles=[gradient], features=['ENHANCED_ROLE_COLORS'])
    with pytest.raises(ValueError):
        p.guild(1, roles=[gradient])
    assert p.application(1, flags_new=str(2**35 + 7))['flags'] == 7
    assert p.application(1, flags=8)['flags_new'] == '8'
    legacy = p.application(1, flags=2**31 - 1)
    del legacy['flags_new']
    p.validate('application', legacy)
    with pytest.raises(ValueError):
        p.validate('application', dict(legacy, flags=2**31))
    for bad in (dict(flags=2**31), dict(flags=1, flags_new='2')):
        with pytest.raises(ValueError):
            p.application(1, **bad)


def test_interaction_details():
    for kind in (3, 5, 6, 7, 8):
        data = dict(custom_id='c', component_type=kind)
        with pytest.raises(ValueError):
            p.interaction(1, type=3, data=data)
        p.interaction(1, type=3, data=dict(data, values=['1']))
    with pytest.raises(ValueError):
        p.interaction(1, type=3, data=dict(data, values=['bad']))
    for bad in (
        dict(type=1, data={}),
        dict(type=1, locale='en-US'),
        dict(guild_id='9', authorizing_integration_owners={'0': '8'}),
        dict(authorizing_integration_owners={'0': '8'}),
        dict(context=2, authorizing_integration_owners={'0': '0'}),
    ):
        with pytest.raises(ValueError):
            p.interaction(1, **bad)
    p.interaction(1, authorizing_integration_owners={'0': '0', '1': '2'})
    with pytest.raises(ValueError):
        p.validate('resolved', {'channels': {'1': {}}})
    p.validate(
        'application_command_interaction_data_option',
        dict(name='group', type=1, options=[dict(name='arg', type=3, value='abc')]),
    )
    for bad in (dict(type=1, value='x'), dict(type=3, options=[]), dict(type=3), dict(type=3, value='v', options=[])):
        with pytest.raises(ValueError):
            p.validate('application_command_interaction_data_option', dict(name='x', **bad))
    meta = dict(id='1', type=5, user=p.user(1), authorizing_integration_owners={})
    inner = dict(meta, triggering_interaction_metadata=dict(meta, type=2))
    p.message(1, interaction_metadata=inner)
    with pytest.raises(ValueError):
        p.message(1, interaction_metadata=dict(meta, triggering_interaction_metadata=inner))


def test_numeric_ids():
    p.message(
        5,
        type=19,
        guild_id='9',
        message_reference=dict(message_id='03', channel_id='01', guild_id='09'),
        referenced_message=p.message(3),
    )
    p.guild(9, roles=[p.role('09')])
    p.interaction(1, guild_id='09', authorizing_integration_owners={'0': '9'})
    p.validate('resolved', dict(users={'01': p.user(1)}, members={'001': dict(roles=[], joined_at=None)}))
