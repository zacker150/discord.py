import asyncio

import discord
import pytest
from discord.http import HTTPClient, handle_message_parameters

from fakes import payloads
from fakes.http import FakeSession, Rest
from fakes.interactions import Interactions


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
