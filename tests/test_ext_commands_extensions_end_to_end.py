"""The extensions of a bot that is logged in to the fake Discord of tests/fakes on 127.0.0.1 change while people use its commands."""

from __future__ import annotations

import asyncio
import contextlib
import time

import pytest

import discord
from discord.ext import commands

from extension_files import cancel, ext, gates, outcome, registered  # noqa: F401
from fakes import payloads
from fakes.clock import until
from fakes.gateway import PRIVILEGED, Gateway, Server
from fakes.http import Limits, Rest, server
from fakes.interactions import Interactions

BOT, GUILD, CHANNEL, USER, OWNER = 900, 10, 20, 1, 2

SOURCE = """
VERSION = {version}

@commands.hybrid_group()
async def admin(ctx): pass

@admin.command()
async def ban(ctx): await ctx.send(f'ban {{VERSION}}')

class Info(commands.Cog):
    async def cog_load(self):
        if 'load' in gates.hold: await gates.wait('load')

    async def cog_unload(self):
        if 'unload' in gates.hold: await gates.wait('unload')

    @commands.hybrid_command()
    async def version(self, ctx): await ctx.send(f'version {{VERSION}}')

    @commands.command()
    async def slow(self, ctx):
        await ctx.send(f'slow {{VERSION}}')
        await gates.wait('slow')
        await ctx.send(f'slow {{VERSION}} ends')

async def setup(bot):
    bot.add_command(admin)
    await bot.add_cog(Info())
"""


class Bot(commands.Bot):
    """Its owner changes the extension with commands. Errors are replies too."""

    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = intents.members = True
        super().__init__('!', intents=intents, help_command=None, chunk_guilds_at_startup=False, guild_ready_timeout=0)
        for method in (self.load_extension, self.reload_extension, self.unload_extension):
            self.add_command(self.owner_command(method))
        self.tree.error(self.on_tree_error)

    def owner_command(self, method):
        async def callback(ctx):
            await ctx.send(await outcome(method('ext_a')))

        return commands.Command(callback, name=method.__name__.partition('_')[0])

    async def setup_hook(self):
        await self.load_extension('ext_a')
        await self.tree.sync()

    async def on_command_error(self, ctx, error):
        await ctx.send(type(error).__name__)

    async def on_tree_error(self, interaction, error):
        await interaction.response.send_message(type(error).__name__)


class Guild:
    """The guild of a bot: what its members do there, and what the bot answers."""

    def __init__(self, bot):
        self.bot = bot
        self.replies = asyncio.Queue()
        self.members = {id: payloads.member(id, user=payloads.user(id, bot=id == BOT)) for id in (USER, OWNER, BOT)}
        members = list(self.members.values())
        guild = payloads.guild(GUILD, channels=[payloads.channel(CHANNEL)], members=members, member_count=len(members))
        self.gateway = Gateway(time.monotonic, [guild], bot_id=BOT, privileged=PRIVILEGED)
        self.server = Server(self.gateway)
        self.api = Interactions(BOT)
        self.server.link(self.api.store)
        self.api.store.listeners.append(self.listen)

    def listen(self, name, message):
        if name == 'MESSAGE_CREATE' and message['author']['id'] == str(BOT):
            self.replies.put_nowait(message['content'])

    @contextlib.asynccontextmanager
    async def connected(self):
        """Log the bot in, and close it afterwards. The fakes check that it did nothing that Discord forbids."""
        # A bot sleeps in real time until a rate limit is over, so the limits are over 100 times as fast
        rest = Rest(limits=Limits.measured(scale=0.01, now=time.monotonic), gateways=[self.gateway])
        rest.mount(self.api, ('PUT', f'/applications/{BOT}/commands'), ('POST', f'/channels/{CHANNEL}/messages'), auth=True)
        rest.mount(self.api, ('POST', '/interactions/.*/callback'))
        async with server(rest), self.server, self.server.running(self.bot, login=False) as running:
            await asyncio.wait_for(until(lambda: self.bot.is_ready() or running.done()), 10)
            if running.done():
                await running
            yield self
        self.api.assert_clean()
        assert self.replies.empty()
        assert all(response.accepted for response in self.api.responses.values())

    def synced(self):
        """The application commands that Discord knows, by name."""
        return {command['name']: command for command in self.api.commands[None].values()}

    def message(self, content, user):
        self.api.store.write({'content': content}, time.time(), str(CHANNEL), author=self.members[user]['user'])

    def slash(self, name, user):
        """Use a slash command, 'group child' for a subcommand. Discord offers those that were synced."""
        name, *children = name.split()
        command = self.synced()[name]
        data = {key: command[key] for key in ('id', 'name', 'type')}
        if children:
            data['options'] = [{'name': child, 'type': 1, 'options': []} for child in children]
        event = self.api.deliver(time.time, data=data, user_id=user, guild_id=GUILD, channel_id=CHANNEL)
        self.server.dispatch('INTERACTION_CREATE', event)

    async def replied(self, text):
        """The next reply of the bot has to be this one."""
        reply = None
        with contextlib.suppress(asyncio.TimeoutError):
            reply = await asyncio.wait_for(self.replies.get(), 10)
        assert reply == text


async def expect(guild, version):
    """Use a text command and a slash command, and a subcommand of a group as both."""
    for send, name, reply in [
        (guild.message, '!version', f'version {version}'),
        (guild.message, '!admin ban', f'ban {version}'),
        (guild.slash, 'version', f'version {version}'),
        (guild.slash, 'admin ban', f'ban {version}'),
    ]:
        send(name, USER)
        await guild.replied(reply if version else 'CommandNotFound')


@pytest.mark.asyncio
async def test_commands_are_used_while_their_extension_changes(ext, gates):
    bot = Bot()
    guild = Guild(bot)

    async def owner(command, reply):
        guild.message(f'!{command}', OWNER)
        await guild.replied(reply)

    ext('ext_a.py', SOURCE.format(version=1))
    async with guild.connected():
        assert sorted(guild.synced()) == ['admin', 'version']
        await expect(guild, 1)
        await owner('load', 'ExtensionAlreadyLoaded')

        # A command that is running goes on with the old version
        guild.message('!slow', USER)
        await guild.replied('slow 1')
        ext('ext_a.py', SOURCE.format(version=2))
        await owner('reload', 'ok')
        gates.release('slow')
        await guild.replied('slow 1 ends')
        await expect(guild, 2)

        # The new version fails at the end of setup, so the old one comes back with its groups
        ext('ext_a.py', SOURCE.format(version=3) + "    raise RuntimeError('new')\n")
        for _ in range(2):
            await owner('reload', 'ExtensionFailed')
            await expect(guild, 2)

        # Nothing is left of a reload that is cancelled, and the next load works
        for version, hook in [(4, 'unload'), (5, 'load')]:
            ext('ext_a.py', SOURCE.format(version=version))
            gates.hold = {hook}
            task = await gates.start(bot.reload_extension('ext_a'))
            await owner('unload', 'ExtensionNotLoaded')  # refused while the reload is not over
            await cancel(task)
            gates.hold = set()
            await expect(guild, None)
            assert 'extensions' not in registered(bot)
            await owner('load', 'ok')
            await expect(guild, version)

        await owner('unload', 'ok')
        await expect(guild, None)
        assert registered(bot, 'ext_a') == {'commands': ['load', 'reload', 'unload']}
        await owner('unload', 'ExtensionNotLoaded')
