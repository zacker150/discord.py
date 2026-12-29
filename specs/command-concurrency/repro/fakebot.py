"""A real commands.Bot that is fed gateway events by hand.  Nothing here touches the network.

The library code under test is not patched.  A message's time is part of its id, so no clock has to be faked.
"""

import asyncio
import datetime
import itertools
import logging
import sys

import discord
from discord.ext import commands

GUILD, OTHER_GUILD = 10, 11
CATEGORY_A, CATEGORY_B, CHANNEL, THREAD = 20, 21, 22, 23
NOW = 1_700_000_000.0  # the time messages are sent, unless a script says otherwise
_serial = itertools.count(1)


def snowflake(at: float) -> str:
    return str(discord.utils.time_snowflake(datetime.datetime.fromtimestamp(at, datetime.timezone.utc)) + next(_serial))


def role(id: int, position: int) -> dict:
    return {
        'id': str(id), 'name': f'role{id}', 'position': position, 'permissions': '0', 'color': 0, 'colors': {'primary_color': 0},
        'hoist': False, 'managed': False, 'mentionable': False, 'flags': 0,
    }  # fmt: skip


def user(id: int) -> dict:
    return {'id': str(id), 'username': f'user{id}', 'discriminator': '0', 'avatar': None, 'global_name': None}


def member(id: int, roles=()) -> dict:
    return {'user': user(id), 'roles': [str(r) for r in roles], 'joined_at': None, 'deaf': False, 'mute': False, 'flags': 0}


def text_channel(category: int) -> dict:
    return {
        'id': str(CHANNEL),
        'type': 0,
        'name': 'general',
        'position': 0,
        'parent_id': str(category),
        'permission_overwrites': [],
        'nsfw': False,
    }


class FakeBot(commands.Bot):
    def __init__(self) -> None:
        super().__init__('!', intents=discord.Intents.all(), help_command=None)
        self.errors = []
        self.running = set()  # names of invocations whose callback runs now
        self.most = 0
        self.order = []
        self.tasks = {}  # user id -> asyncio task of the latest invocation
        self.gates = {}

    async def on_command_error(self, ctx, error) -> None:
        self.errors.append((ctx.author.id, error))

    async def body(self, ctx) -> None:
        """What every test command does: run until finish(user id)."""
        name = ctx.author.id
        self.running.add(name)
        self.order.append(name)
        self.most = max(self.most, len(self.running))
        try:
            await self.gates.setdefault(name, asyncio.Event()).wait()
        finally:
            self.running.discard(name)
            self.gates.pop(name, None)

    def finish(self, name: int) -> None:
        self.gates[name].set()

    # Gateway events

    def message(self, content: str, author: int, *, at: float = NOW, guild: int = GUILD, channel: int = CHANNEL) -> None:
        self._connection.parse_message_create({
            'id': snowflake(at), 'channel_id': str(channel if guild == GUILD else guild + 1000), 'guild_id': str(guild),
            'author': user(author), 'content': content, 'timestamp': '2023-11-14T22:13:20+00:00', 'edited_timestamp': None,
            'tts': False, 'mention_everyone': False, 'mentions': [], 'mention_roles': [], 'attachments': [], 'embeds': [],
            'pinned': False, 'type': 0,
        })  # fmt: skip

    def slash(self, name: str, author: int, *, at: float = NOW, options=(), target=None) -> None:
        """With target, a user id: the user context menu `name` on that user."""
        data = {'id': '1', 'type': 1, 'name': name, 'options': list(options)}
        if target is not None:
            data = {'id': '1', 'type': 2, 'name': name, 'target_id': str(target)}
            data['resolved'] = {'users': {str(target): user(target)}}
        self._connection.parse_interaction_create({
            'id': snowflake(at), 'application_id': '1', 'type': 2, 'token': 'x', 'version': 1, 'guild_id': str(GUILD),
            'channel_id': str(CHANNEL), 'channel': {**text_channel(CATEGORY_A), 'permissions': '0'},
            'member': {**member(author), 'permissions': '0'}, 'app_permissions': '0', 'locale': 'en-US', 'entitlements': [],
            'authorizing_integration_owners': {}, 'context': 0, 'attachment_size_limit': 0,
            'data': data,
        })  # fmt: skip

    def change_roles(self, author: int, roles) -> None:
        self._connection.parse_guild_member_update({**member(author, roles), 'guild_id': str(GUILD)})


def guild_data(id: int, members) -> dict:
    main = id == GUILD
    return {
        'id': str(id), 'name': 'guild', 'member_count': len(members), 'roles': [role(id, 0), role(101, 1), role(102, 2)],
        'emojis': [], 'stickers': [], 'features': [], 'voice_states': [], 'presences': [], 'members': members, 'owner_id': '1',
        'verification_level': 0, 'default_message_notifications': 0, 'explicit_content_filter': 0, 'mfa_level': 0,
        'premium_tier': 0, 'nsfw_level': 0, 'system_channel_flags': 0, 'preferred_locale': 'en-US', 'afk_timeout': 0,
        'large': False,
        'channels': [
            {'id': str(CATEGORY_A), 'type': 4, 'name': 'a', 'position': 0, 'permission_overwrites': [], 'nsfw': False},
            {'id': str(CATEGORY_B), 'type': 4, 'name': 'b', 'position': 1, 'permission_overwrites': [], 'nsfw': False},
            text_channel(CATEGORY_A),
        ] if main else [{**text_channel(0), 'id': str(id + 1000), 'parent_id': None}],
        'threads': [{
            'id': str(THREAD), 'type': 11, 'name': 'thread', 'parent_id': str(CHANNEL), 'owner_id': '1', 'message_count': 0,
            'member_count': 1, 'rate_limit_per_user': 0,
            'thread_metadata': {'archived': False, 'auto_archive_duration': 60, 'archive_timestamp': '2023-11-14T22:13:20+00:00', 'locked': False},
        }] if main else [],
    }  # fmt: skip


async def settle() -> None:
    """Let every task run until it waits for something that a script controls."""
    for _ in range(50):
        await asyncio.sleep(0)


async def make_bot(roles=None) -> FakeBot:
    """roles: user id -> role ids.  Members 1..200 exist."""
    logging.disable(logging.CRITICAL)
    roles = roles or {}
    bot = FakeBot()
    await bot._async_setup_hook()
    state = bot._connection
    state.user = discord.ClientUser(state=state, data=user(999))
    for id in (GUILD, OTHER_GUILD):
        state._add_guild_from_data(guild_data(id, [member(i, roles.get(i, ())) for i in range(1, 201)]))
    return bot


def finish(script, *, bug: bool = True, seconds: float = 20) -> None:
    """Run a script.  Exit code 0 means that the bug was reproduced, or with bug=False that all is well."""

    async def main() -> bool:
        return await asyncio.wait_for(script(), seconds)

    result = asyncio.run(main())
    if bug:
        print('REPRODUCED' if result else 'NOT REPRODUCED')
    else:
        print('OK' if result else 'BROKEN')
    sys.exit(0 if result else 1)
