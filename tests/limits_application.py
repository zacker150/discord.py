"""Bots with limited commands, and Discord's side of them, put together from tests/fakes.

An Application has the scenery that these tests need: a guild with users, roles and channels, and what users do there.
What Discord does with it comes from tests/fakes.
"""

from __future__ import annotations

import contextlib
import time

import discord
from discord.ext import commands

from fakes import payloads
from fakes.clock import until
from fakes.gateway import PRIVILEGED, Gateway, Server
from fakes.interactions import Interactions
from fakes.messages import Ids

NOW = 1_700_000_000.0  # when the tests begin, by Discord's clock
GUILD, CATEGORY_A, CATEGORY_B, LOW_ROLE, HIGH_ROLE = 10, 20, 21, 101, 102
USERS = range(1, 21)
BOT = dict(command_prefix='!', intents=discord.Intents.all(), help_command=None, guild_ready_timeout=0)


def sent(source):
    """When a command was sent, in seconds after NOW."""
    source = source.message if isinstance(source, commands.Context) else source
    return int(source.created_at.timestamp() - NOW)


class World:
    """What all bots of a test share: Discord's clock and IDs. The clock moves only when a test says so.

    The clock of the bots can be ahead of it.
    """

    def __init__(self, ahead=0):
        self.seconds = 0
        self.ahead = ahead
        self.ids = Ids()

    def now(self):
        return NOW + self.seconds

    def local(self):
        return NOW + self.seconds + self.ahead


class Application:
    """One bot in the guild. Users are numbers, and `roles` maps some of them to their roles.

    Channels are numbers too, and `channels` has the category of each. Each channel has a thread. No bot sees the channels
    of another one, so a test can choose which bot gets a message.
    """

    def __init__(
        self,
        bot,
        id,
        world,
        *,
        roles=None,
        categories=(CATEGORY_A, CATEGORY_B),
        channels=(CATEGORY_A, CATEGORY_A, CATEGORY_B),
    ):
        self.bot = bot
        self.id = str(id)
        self.world = world
        self.api = Interactions(id, ids=world.ids)
        self.api.store.listeners.append(self.publish)
        self.members = {user: payloads.member(user, user=payloads.user(user, username=f'user{user}')) for user in USERS}
        for user, ids in (roles or {}).items():
            self.members[user]['roles'] = [str(role) for role in ids]
        self.channels = [
            payloads.channel(f'{id}{index}', parent_id=str(category)) for index, category in enumerate(channels)
        ]
        self.threads = [
            payloads.thread(f'{id}{100 + index}', parent_id=channel['id']) for index, channel in enumerate(self.channels)
        ]
        members = [*self.members.values(), payloads.member(id, user=payloads.user(id, bot=True))]
        guild = payloads.guild(
            GUILD,
            roles=[payloads.role(GUILD), payloads.role(LOW_ROLE, position=1), payloads.role(HIGH_ROLE, position=2)],
            channels=[*(payloads.channel(category, type=4) for category in categories), *self.channels],
            threads=self.threads,
            members=members,
            member_count=len(members),
        )
        self.gateway = Gateway(time.monotonic, [guild], token=f'token-{id}', bot_id=id, privileged=PRIVILEGED)
        self.server = Server(self.gateway)

    def publish(self, name, data):
        """Tell the bot about a message."""
        self.server.publish(name, data)

    def dispatch(self, name, data):
        self.server.dispatch(name, dict(data, guild_id=str(GUILD)))

    @contextlib.asynccontextmanager
    async def connected(self, **options):
        """Log the bot in, and close it afterwards. The options are those of Server.running."""
        async with self.server.running(self.bot, **options) as running:
            await until(lambda: self.bot.is_ready() or running.done())
            if running.done():
                await running
            yield self
        self.api.assert_clean()
        await self.server.cleanup()

    def register(self):
        """Register the application commands, as bot.tree.sync() does, but without a request over HTTP."""
        commands = [command.to_dict(self.bot.tree) for command in self.bot.tree.get_commands()]
        status, _, body = self.api.handle('PUT', f'/applications/{self.id}/commands', {}, commands, self.world.now)
        assert status == 200, body

    def registered(self):
        """The registered application commands by name."""
        return {command['name']: command for command in self.api.commands.get(None, {}).values()}

    # What users do

    def message(self, content, user, *, at=None, channel=0, thread=False):
        self.wait_until(at)
        where = (self.threads if thread else self.channels)[channel]['id']
        author = self.members[user]['user']
        return self.api.store.write({'content': content}, self.world.now(), where, author=author)

    def edit(self, message, content, *, at=None):
        self.wait_until(at)
        self.api.store.write({'content': content}, self.world.now(), message['channel_id'], previous=message)

    def message_data(self, content, user, *, at=None):
        """A message in channel 0 as the gateway sends it. The bot does not get it."""
        return payloads.message(
            self.world.ids(self.world.now() if at is None else NOW + at),
            content=content,
            author=self.members[user]['user'],
            channel_id=self.channels[0]['id'],
            guild_id=str(GUILD),
        )

    def slash(self, name, user, *, at=None, channel=0, thread=False, target=None, **arguments):
        """Use a command, 'group child' for a subcommand, or a user menu that has a target. Arguments are texts."""
        self.wait_until(at)
        name, *children = name.split()
        command = self.registered()[name]  # Discord offers no others
        data = {key: command[key] for key in ('id', 'name', 'type')}
        options = [{'name': argument, 'type': 3, 'value': value} for argument, value in arguments.items()]
        for child in reversed(children):
            options = [{'name': child, 'type': 1, 'options': options}]
        if options:
            data['options'] = options
        if target is not None:
            data.update(target_id=str(target), resolved={'users': {str(target): self.members[target]['user']}})
        member = {key: value for key, value in self.members[user].items() if key != 'pending'}
        where = (self.threads if thread else self.channels)[channel]
        event = self.api.deliver(
            self.world.now,
            data=data,
            user_id=user,
            channel_id=where['id'],
            channel={**where, 'permissions': '0'},
            guild_id=GUILD,
            member={**member, 'permissions': '0'},
        )
        self.dispatch('INTERACTION_CREATE', event)

    def invoke(self, kind, name, user, **kwargs):
        if kind == 'text':
            self.message('!' + name, user, **kwargs)
        else:
            self.slash(name, user, **kwargs)

    def change_roles(self, user, roles):
        self.members[user]['roles'] = [str(role) for role in roles]
        self.dispatch('GUILD_MEMBER_UPDATE', dict(self.members[user], avatar=None, banner=None))

    def move_channel(self, channel, category):
        self.channels[channel]['parent_id'] = str(category)
        self.dispatch('CHANNEL_UPDATE', self.channels[channel])

    def delete_channel(self, channel):
        self.dispatch('CHANNEL_DELETE', self.channels[channel])

    def wait_until(self, at):
        if at is not None:
            assert at >= self.world.seconds, "Discord's clock never goes back"
            self.world.seconds = at
