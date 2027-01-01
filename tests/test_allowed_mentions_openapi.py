import asyncio

import discord
import pytest
from discord.http import HTTPClient, handle_message_parameters

from fakes.http import FakeSession, Rest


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
