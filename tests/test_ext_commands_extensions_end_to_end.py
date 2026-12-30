"""The extensions of a bot that is connected to a fake Discord on 127.0.0.1 change while people use its commands."""

from __future__ import annotations

import pytest

import discord
from discord.ext import commands

from extension_files import cancel, ext, gates, outcome, registered  # noqa: F401
from fake_discord import FakeDiscord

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


async def expect(discord_, version):
    """Use a text command, a subcommand of a group and a slash command."""
    for send, name, reply in [
        (discord_.message, '!version', f'version {version}'),
        (discord_.message, '!admin ban', f'ban {version}'),
        (discord_.slash, 'version', f'version {version}'),
    ]:
        await send(name, 1)
        await discord_.replied(reply if version else 'CommandNotFound')


@pytest.mark.asyncio
async def test_commands_are_used_while_their_extension_changes(monkeypatch, ext, gates):
    bot = Bot()

    async def owner(command, reply):
        await discord_.message(f'!{command}', 2)
        await discord_.replied(reply)

    ext('ext_a.py', SOURCE.format(version=1))
    async with FakeDiscord.run(monkeypatch) as server, server.connected(bot) as discord_:
        assert server.synced == {'bot': ['admin', 'version']}
        await expect(discord_, 1)
        await owner('load', 'ExtensionAlreadyLoaded')

        # A command that is running goes on with the old version
        await discord_.message('!slow', 1)
        await discord_.replied('slow 1')
        ext('ext_a.py', SOURCE.format(version=2))
        await owner('reload', 'ok')
        gates.release('slow')
        await discord_.replied('slow 1 ends')
        await expect(discord_, 2)

        # The new version fails at the end of setup, so the old one comes back with its groups
        ext('ext_a.py', SOURCE.format(version=3) + "    raise RuntimeError('new')\n")
        for _ in range(2):
            await owner('reload', 'ExtensionFailed')
            await expect(discord_, 2)

        # Nothing is left of a reload that is cancelled, and the next load works
        for version, hook in [(4, 'unload'), (5, 'load')]:
            ext('ext_a.py', SOURCE.format(version=version))
            gates.hold = {hook}
            task = await gates.start(bot.reload_extension('ext_a'))
            await owner('unload', 'ExtensionNotLoaded')  # refused while the reload is not over
            await cancel(task)
            gates.hold = set()
            await expect(discord_, None)
            assert 'extensions' not in registered(bot)
            await owner('load', 'ok')
            await expect(discord_, version)

        await owner('unload', 'ok')
        await expect(discord_, None)
        assert registered(bot, 'ext_a') == {'commands': ['load', 'reload', 'unload']}
        await owner('unload', 'ExtensionNotLoaded')
