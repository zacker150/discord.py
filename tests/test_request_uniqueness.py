import asyncio
from contextlib import asynccontextmanager

import discord
import pytest
from discord.http import HTTPClient, handle_message_parameters

from fakes import payloads
from fakes.http import FakeSession, Rest
from fakes.interactions import Interactions


@asynccontextmanager
async def rest_client(fake):
    async with FakeSession(fake) as session, discord.Client(intents=discord.Intents.none()) as client:
        setattr(client.http, '_HTTPClient__session', session)
        client.http.token = 'bot'
        yield client


@pytest.mark.asyncio
@pytest.mark.parametrize('field', ['users', 'roles'])
async def test_allowed_mentions_serializes_unique_ids_through_rest(field):
    # Use distinct objects for the same snowflake to exercise ID equality.
    original = [discord.Object(3), discord.Object(2), discord.Object(3), discord.Object(4), discord.Object(2)]
    mentions = discord.AllowedMentions.none().merge(discord.AllowedMentions(**{field: original}))
    with Rest() as fake:
        async with FakeSession(fake) as session:
            client = HTTPClient(asyncio.get_running_loop())
            setattr(client, '_HTTPClient__session', session)
            client.token = 'bot'
            with handle_message_parameters(content='audit', allowed_mentions=mentions) as params:
                message = await client.send_message(2, params=params)
            assert message['content'] == 'audit'
            assert fake.requests[-1].body['allowed_mentions'][field] == [3, 2, 4]
    assert [item.id for item in original] == [3, 2, 3, 4, 2]


def test_overlapping_channel_annotations_send_each_type_once():
    @discord.app_commands.command()
    async def audit(interaction: discord.Interaction, channel: discord.abc.GuildChannel | discord.TextChannel):
        pass

    tree = discord.app_commands.CommandTree(discord.Client(intents=discord.Intents.none()))
    command = audit.to_dict(tree)
    expected = [13, 2, 0, 5, 4, 15, 16]
    assert [kind.value for kind in audit.parameters[0].channel_types] == expected
    assert command['options'][0]['channel_types'] == expected

    fake = Interactions()
    commands = '/applications/1/commands'
    status, _, created = fake.handle('POST', commands, {}, command, lambda: 0)
    assert status == 201 and created['options'][0]['channel_types'] == expected
    command['options'][0]['channel_types'].append(0)
    status, _, error = fake.handle('POST', commands, {}, command, lambda: 0)
    assert status == 400 and error['code'] == 50035


@pytest.mark.asyncio
async def test_channel_select_serializes_unique_channel_types():
    types = [discord.ChannelType.voice, discord.ChannelType.text, discord.ChannelType.category]
    original = [types[0], types[1], types[0], types[2], types[1]]
    select = discord.ui.ChannelSelect(channel_types=original)

    with Rest() as fake:
        async with FakeSession(fake) as session, discord.Client(intents=discord.Intents.none()) as client:
            setattr(client.http, '_HTTPClient__session', session)
            client.http.token = 'bot'
            view = discord.ui.View()
            view.add_item(select)
            channel = client.get_partial_messageable(2)
            await channel.send(view=view)
            component = fake.requests[-1].body['components'][0]['components'][0]
            assert component['channel_types'] == [channel_type.value for channel_type in types]

    assert select.channel_types == original
    assert original == [types[0], types[1], types[0], types[2], types[1]]


@pytest.mark.parametrize('transport', ['rest', 'interaction', 'modal'])
def test_fake_rejects_repeated_channel_types(transport):
    selector = dict(type=8, custom_id='audit')
    if transport == 'rest':
        fake = Rest()
        path = '/channels/2/messages'
        auth = {'headers': {'Authorization': 'Bot bot'}}
    else:
        fake = Interactions()
        path = '/channels/2/messages'
        auth = {}
    if transport == 'modal':
        event = fake.deliver(lambda: 0)
        path = f'/interactions/{event["id"]}/{event["token"]}/callback'

    def send(types):
        select = dict(selector, channel_types=types)
        if transport == 'modal':
            components = [dict(type=18, label='Channel', component=select)]
            body = dict(type=9, data=dict(title='Audit', custom_id='audit', components=components))
        else:
            body = dict(components=[dict(type=1, components=[select])])
        return fake.handle('POST', path, {}, body, lambda: 0, **auth)

    status, _, error = send([0, 2, 0])
    assert (status, error['code']) == (400, 50035)
    assert not fake.messages and not fake.store.events
    assert send([0, 2])[0] == (204 if transport == 'modal' else 200)


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['create', 'edit'])
async def test_automod_serializes_unique_exempt_roles_and_channels(operation):
    roles = [discord.Object(id) for id in (3, 2, 3, 4, 2)]
    channels = [discord.Object(id) for id in (7, 8, 8, 6, 7)]
    state = {
        'id': '1',
        'guild_id': '2',
        'name': 'audit',
        'creator_id': '1',
        'event_type': 1,
        'trigger_type': 1,
        'trigger_metadata': {'keyword_filter': ['audit']},
        'enabled': False,
        'exempt_roles': [],
        'exempt_channels': [],
        'actions': [],
    }

    class AutoMod:
        def handle(self, method, path, query, body, now, *, files=None):
            for field in ('exempt_roles', 'exempt_channels'):
                values = body.get(field, [])
                if len(values) != len(set(values)):
                    return 400, {}, {'code': 50035, 'message': 'Duplicate exemptions'}
            state.update(body)
            return 200, {}, state

    with Rest() as fake:
        fake.mount(
            AutoMod(),
            ('POST', '/guilds/2/auto-moderation/rules'),
            ('PATCH', '/guilds/2/auto-moderation/rules/1'),
        )
        async with FakeSession(fake) as session, discord.Client(intents=discord.Intents.none()) as client:
            setattr(client.http, '_HTTPClient__session', session)
            client.http.token = 'bot'
            guild = discord.Guild(data=payloads.guild(2), state=client._connection)
            if operation == 'create':
                rule = await guild.create_automod_rule(
                    name='audit',
                    event_type=discord.AutoModRuleEventType.message_send,
                    trigger=discord.AutoModTrigger(keyword_filter=['audit']),
                    actions=[discord.AutoModRuleAction(type=discord.AutoModRuleActionType.block_message)],
                    exempt_roles=roles,
                    exempt_channels=channels,
                )
                assert fake.requests[-1].body['exempt_roles'] == ['3', '2', '4']
                assert fake.requests[-1].body['exempt_channels'] == ['7', '8', '6']
            else:
                rule = discord.AutoModRule(data=state, guild=guild, state=client._connection)
                rule = await rule.edit(exempt_roles=roles, exempt_channels=channels)
                assert fake.requests[-1].body['exempt_roles'] == [3, 2, 4]
                assert fake.requests[-1].body['exempt_channels'] == [7, 8, 6]

            assert rule.exempt_role_ids == {2, 3, 4}
            assert rule.exempt_channel_ids == {6, 7, 8}
            await rule.edit(exempt_roles=[], exempt_channels=[])
            assert fake.requests[-1].body == {'exempt_roles': [], 'exempt_channels': []}
    assert [role.id for role in roles] == [3, 2, 3, 4, 2]
    assert [channel.id for channel in channels] == [7, 8, 8, 6, 7]


@pytest.mark.asyncio
@pytest.mark.parametrize('channel_class', [discord.TextChannel, discord.VoiceChannel, discord.StageChannel, discord.Thread])
@pytest.mark.parametrize('mode', ['single', 'two', 'bulk'])
async def test_delete_messages_counts_distinct_ids_before_choosing_route(channel_class, mode):
    with Rest() as fake:
        async with rest_client(fake) as client:
            guild = discord.Guild(data=payloads.guild(2), state=client._connection)
            if channel_class is discord.Thread:
                channel = discord.Thread(guild=guild, state=client._connection, data=payloads.thread(3))
            else:
                fields = {
                    discord.TextChannel: {'type': 0},
                    discord.VoiceChannel: {'type': 2, 'bitrate': 64000, 'user_limit': 0},
                    discord.StageChannel: {'type': 13, 'bitrate': 64000, 'user_limit': 0},
                }
                channel = channel_class(
                    guild=guild, state=client._connection, data=payloads.channel(3, **fields[channel_class])
                )

            await channel.delete_messages(iter(()))
            assert fake.requests == []

            if mode == 'single':
                message = await channel.send('single')
                original = [message, discord.Object(message.id)]
                await channel.delete_messages(original, reason='single')
                single = fake.requests[-1]
                assert single.headers['X-Audit-Log-Reason'] == 'single'
                assert (single.method, single.path, single.status) == ('DELETE', f'/channels/3/messages/{message.id}', 204)
                assert [item.id for item in original] == [message.id, message.id]
                assert fake.messages == {}
                return

            first = discord.utils.time_snowflake(discord.utils.utcnow())
            count = 2 if mode == 'two' else 100
            ids = list(range(first, first - count, -1))
            for ident in ids:
                fake.messages[str(ident)] = payloads.message(ident, channel_id='3', flags=0)
            entries = ids + ids[:50] if mode == 'bulk' else ids
            original = [discord.Object(ident) for ident in entries]
            request_count = len(fake.requests)
            await channel.delete_messages(iter(original), reason='bulk')
            assert len(fake.requests) == request_count + 1
            bulk = fake.requests[-1]
            assert (bulk.method, bulk.path, bulk.status) == ('POST', '/channels/3/messages/bulk-delete', 204)
            assert bulk.body['messages'] == ids
            assert bulk.headers['X-Audit-Log-Reason'] == 'bulk'
            assert [item.id for item in original] == entries
            assert fake.messages == {}
            assert fake.store.events[-1] == ('MESSAGE_DELETE_BULK', {'ids': list(map(str, ids)), 'channel_id': '3'})

            request_count = len(fake.requests)
            with pytest.raises(discord.ClientException, match='100'):
                await channel.delete_messages(discord.Object(ident) for ident in range(101))
            assert len(fake.requests) == request_count


@pytest.mark.asyncio
async def test_purge_bulk_strategy_can_collapse_to_one_delete(monkeypatch):
    with Rest(clock_epoch=int(discord.utils.utcnow().timestamp())) as fake:
        async with rest_client(fake) as client:
            guild = discord.Guild(data=payloads.guild(2), state=client._connection)
            channel = discord.TextChannel(guild=guild, state=client._connection, data=payloads.channel(3))
            message = await channel.send('repeated history entry')

            async def history(self, **kwargs):
                yield message
                yield message

            monkeypatch.setattr(discord.TextChannel, 'history', history)
            await channel.purge()
            delete = fake.requests[-1]
            assert (delete.method, delete.path, delete.status) == ('DELETE', f'/channels/3/messages/{message.id}', 204)
            assert str(message.id) not in fake.messages


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['member-edit', 'emoji-create', 'emoji-edit'])
async def test_member_and_emoji_roles_send_distinct_ids(operation):
    original = [discord.Object(ident) for ident in (8, 6, 8, 7, 6)]
    image = b'\x89PNG\r\n\x1a\n'
    with Rest() as fake:
        async with rest_client(fake) as client:
            guild = client._connection._add_guild_from_data(payloads.guild(2))
            if operation == 'member-edit':
                fake.members['2', '3'] = data = payloads.member(3)
                member = discord.Member(data=data, guild=guild, state=client._connection)
                updated = await member.edit(roles=original)
                assert updated is not None
                assert list(updated._roles) == [6, 7, 8]
                await member.edit(roles=[])
            elif operation == 'emoji-create':
                created = await guild.create_custom_emoji(name='created', image=image, roles=original)
                assert created.name == 'created'
                assert list(created._roles) == [6, 7, 8]
                await guild.create_custom_emoji(name='unrestricted', image=image)
            else:
                emoji = await guild.create_custom_emoji(name='editable', image=image)
                updated = await emoji.edit(roles=original)
                assert list(updated._roles) == [6, 7, 8]
                await updated.edit(roles=[])

            assert fake.requests[-2].body['roles'] == [8, 6, 7]
            assert fake.requests[-1].body['roles'] == []
    assert [role.id for role in original] == [8, 6, 8, 7, 6]


@pytest.mark.asyncio
@pytest.mark.parametrize('method', ['GET', 'POST'])
async def test_prune_requests_send_distinct_role_ids(method):
    roles = [discord.Object(ident) for ident in (8, 6, 8, 7, 6)]
    path = '/guilds/2/prune'

    class PruneReply:
        def handle(self, method, path, query, body, now, *, files=None):
            return 200, {}, {'pruned': 2}

    with Rest() as fake:
        fake.mount(PruneReply(), (method, path))
        async with rest_client(fake) as client:
            guild = client._connection._add_guild_from_data(payloads.guild(2))
            prune = guild.estimate_pruned_members if method == 'GET' else guild.prune_members

            assert await prune(days=7, roles=roles) == 2
            request = fake.requests[-1]
            fields = request.query if method == 'GET' else request.body
            assert fields['include_roles'] == '8, 6, 7'

            assert await prune(days=7, roles=[]) == 2
            assert await prune(days=7) == 2
            for request in fake.requests[-2:]:
                fields = request.query if method == 'GET' else request.body
                assert 'include_roles' not in fields

    assert [role.id for role in roles] == [8, 6, 8, 7, 6]


@pytest.mark.parametrize(
    ('method', 'path', 'field', 'success'),
    [
        ('POST', '/channels/3/messages/bulk-delete', 'messages', 204),
        ('PATCH', '/guilds/2/members/3', 'roles', 200),
        ('POST', '/guilds/2/emojis', 'roles', 201),
        ('PATCH', '/guilds/2/emojis/3', 'roles', 200),
    ],
)
def test_rest_rejects_duplicate_ids_before_changing_state(method, path, field, success):
    headers = {'Authorization': 'Bot bot'}
    controls = {'name': 'created', 'image': 'data:image/png;base64,AA=='} if success == 201 else {}
    ids = [8, 6] if field == 'messages' else [8]
    with Rest() as fake:
        fake.members['2', '3'] = payloads.member(3, roles=['7'])
        fake.emojis['2', '3'] = {'id': '3', 'name': 'editable', 'roles': ['7']}
        for ident in (8, 6):
            fake.messages[str(ident)] = payloads.message(ident, channel_id='3', flags=0)

        fake.expect(400)
        status, _, body = fake.handle(method, path, {}, {**controls, field: [*ids, str(ids[0])]}, lambda: 0, headers=headers)
        assert status == 400
        assert body == {
            'code': 50035,
            'message': 'Invalid Form Body',
            'errors': {
                field: {
                    str(len(ids)): {
                        '_errors': [
                            {'code': 'SET_TYPE_ALREADY_CONTAINS_VALUE', 'message': 'The set already contains this value'}
                        ]
                    }
                }
            },
        }
        assert set(fake.messages) == {'6', '8'}
        assert fake.store.events == []
        assert fake.members['2', '3']['roles'] == ['7']
        assert [emoji['roles'] for emoji in fake.emojis.values()] == [['7']]
        status, _, _ = fake.handle(method, path, {}, {**controls, field: ids}, lambda: 0, headers=headers)
        assert status == success


@pytest.mark.parametrize('count', [0, 1, 101])
def test_rest_bulk_delete_rejects_invalid_lengths(count):
    headers = {'Authorization': 'Bot bot'}
    with Rest() as fake:
        fake.messages['1'] = payloads.message(1, channel_id='3', flags=0)
        fake.expect(400)
        status, _, body = fake.handle(
            'POST',
            '/channels/3/messages/bulk-delete',
            {},
            {'messages': list(range(1, count + 1))},
            lambda: 0,
            headers=headers,
        )
        assert status == 400 and body['code'] == 50035
        assert body['errors'] == {
            'messages': {'_errors': [{'code': 'BASE_TYPE_BAD_LENGTH', 'message': 'Must be between 2 and 100 in length.'}]}
        }
        assert set(fake.messages) == {'1'}
        assert fake.store.events == []


@pytest.mark.parametrize('other_id', ['2', '9'], ids=['other-channel', 'unknown'])
def test_rest_bulk_delete_ignores_messages_outside_the_channel(other_id):
    headers = {'Authorization': 'Bot bot'}
    with Rest() as fake:
        fake.messages['1'] = payloads.message(1, channel_id='3', flags=0)
        fake.messages['2'] = payloads.message(2, channel_id='4', flags=0)
        fake.messages['3'] = payloads.message(3, channel_id='3', flags=0)
        status, _, body = fake.handle(
            'POST', '/channels/3/messages/bulk-delete', {}, {'messages': ['1', other_id]}, lambda: 0, headers=headers
        )
        assert status == 204 and body is None
        assert set(fake.messages) == {'2', '3'}
        assert fake.store.events == [('MESSAGE_DELETE_BULK', {'ids': ['1'], 'channel_id': '3'})]


def test_rest_edit_unknown_member_does_not_create_it():
    headers = {'Authorization': 'Bot bot'}
    with Rest() as fake:
        fake.expect(404)
        status, _, body = fake.handle('PATCH', '/guilds/2/members/3', {}, {'roles': ['8']}, lambda: 0, headers=headers)
        assert (status, body['code']) == (404, 10007)
        assert not fake.members
