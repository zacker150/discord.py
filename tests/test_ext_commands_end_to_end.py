"""max_concurrency and cooldowns of a bot that is connected to a fake Discord on 127.0.0.1."""

from __future__ import annotations

import asyncio
import collections

import discord
from discord import app_commands
from discord.ext import commands
import pytest

from fake_discord import HIGH_ROLE, LOW_ROLE, NOW, FakeDiscord


class Bot(commands.Bot):
    """Commands reply when they start, and end when the test sets their user's gate. Errors are replies too."""

    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = intents.members = True
        super().__init__('!', intents=intents, help_command=None, chunk_guilds_at_startup=False, guild_ready_timeout=0)
        self.gates = collections.defaultdict(asyncio.Event)
        self.add_command(ping)
        self.tree.error(self.on_tree_error)

    async def setup_hook(self):
        await self.tree.sync()

    async def work(self, ctx):
        await ctx.send(f'start {ctx.author.id}')
        await self.gates[ctx.author.id].wait()

    async def on_command_error(self, ctx, error):
        await ctx.send(f'{type(error).__name__} {ctx.author.id}')

    async def on_tree_error(self, interaction, error):
        await interaction.response.send_message(f'{type(error).__name__} {interaction.user.id}')


@commands.command()
async def ping(ctx):
    # The bot handles messages in the order it got them. So after the reply, it has seen all earlier ones
    await ctx.send('pong')


@pytest.mark.asyncio
async def test_text_and_slash_invocations_share_a_limit(monkeypatch):
    bot = Bot()

    @bot.hybrid_command()
    @commands.max_concurrency(1, commands.BucketType.guild)
    async def work(ctx):
        await bot.work(ctx)

    async with FakeDiscord.run(monkeypatch) as server, server.connected(bot) as discord_:
        assert server.synced == {'bot': ['work']}
        await discord_.message('!work', 1)
        await discord_.replied('start 1')
        # Whoever is refused must not free the slot of user 1
        for user in (2, 3):
            await discord_.slash('work', user)
            await discord_.replied(f'MaxConcurrencyReached {user}')
        await discord_.message('!work', 4)
        await discord_.replied('MaxConcurrencyReached 4')

        bot.gates[1].set()
        await discord_.message('!ping', 1)
        await discord_.replied('pong')
        await discord_.slash('work', 5)
        await discord_.replied('start 5')
        await discord_.message('!work', 6)
        await discord_.replied('MaxConcurrencyReached 6')
        bot.gates[5].set()


@pytest.mark.parametrize('kind', ['text', 'slash'])
@pytest.mark.asyncio
async def test_waiting_invocations_run_one_by_one_in_order(monkeypatch, kind):
    bot = Bot()

    @bot.hybrid_command()
    @commands.max_concurrency(1, wait=True)
    async def work(ctx):
        await bot.work(ctx)

    async with FakeDiscord.run(monkeypatch) as server, server.connected(bot) as discord_:

        async def invoke(user):
            await (discord_.slash('work', user) if kind == 'slash' else discord_.message('!work', user))

        await invoke(1)
        await discord_.replied('start 1')
        for user in range(2, 6):
            await invoke(user)
            await discord_.message('!ping', 9)
            await discord_.replied('pong')
            # The next one gets the slot, and the one after that waits
            bot.gates[user - 1].set()
            await discord_.replied(f'start {user}')
        bot.gates[5].set()


@pytest.mark.asyncio
async def test_member_gets_another_top_role_while_the_command_runs(monkeypatch):
    bot = Bot()

    @bot.command()
    @commands.max_concurrency(1, commands.BucketType.role)
    async def work(ctx):
        await bot.work(ctx)

    async with FakeDiscord.run(monkeypatch) as server, server.connected(bot) as discord_:
        await discord_.change_roles(1, [LOW_ROLE])
        await discord_.change_roles(2, [LOW_ROLE])
        await discord_.message('!work', 1)
        await discord_.replied('start 1')
        await discord_.change_roles(1, [LOW_ROLE, HIGH_ROLE])
        await discord_.message('!work', 2)
        await discord_.replied('MaxConcurrencyReached 2')
        bot.gates[1].set()
        await discord_.message('!ping', 1)
        await discord_.replied('pong')
        await discord_.message('!work', 2)
        await discord_.replied('start 2')
        bot.gates[2].set()


@pytest.mark.asyncio
async def test_cooldown_ends_after_exactly_its_length(monkeypatch):
    bot = Bot()

    @bot.command()
    @commands.cooldown(1, 60)
    async def text(ctx):
        await ctx.send('done')

    @bot.hybrid_command()
    @commands.cooldown(1, 60)
    async def hybrid(ctx):
        await ctx.send('done')

    @bot.tree.command(description='...')
    @app_commands.checks.cooldown(1, 60)
    async def slash(interaction):
        await interaction.response.send_message('done')

    async with FakeDiscord.run(monkeypatch) as server, server.connected(bot) as discord_:
        sends = (
            lambda at: discord_.message('!text', 1, at=NOW + at),
            lambda at: discord_.slash('hybrid', 1, at=NOW + at),
            lambda at: discord_.slash('slash', 1, at=NOW + at),
        )
        for send in sends:
            for at, reply in ((0, 'done'), (59, None), (60, 'done'), (60, None), (61, None), (120, 'done')):
                await send(at)
                await discord_.replied(reply or 'CommandOnCooldown 1')


class Tools(commands.Cog):
    @commands.hybrid_command()
    @commands.max_concurrency(1)
    async def work(self, ctx):
        await ctx.bot.work(ctx)

    @commands.command()
    @commands.cooldown(1, 60)
    async def text(self, ctx):
        await ctx.send('done')

    @app_commands.command(description='...')
    @app_commands.checks.cooldown(1, 60)
    async def slash(self, interaction):
        await interaction.response.send_message('done')


@pytest.mark.asyncio
async def test_two_bots_with_the_same_cog_do_not_limit_each_other(monkeypatch):
    bots = Bot(), Bot()
    for bot in bots:
        await bot.add_cog(Tools())

    async with FakeDiscord.run(monkeypatch) as server:
        async with server.connected(bots[0], 'first') as first, server.connected(bots[1], 'second') as second:
            for discord_ in (first, second):
                await discord_.slash('work', 1)
                await discord_.replied('start 1')
                await discord_.message('!work', 2)
                await discord_.replied('MaxConcurrencyReached 2')
                await discord_.message('!text', 1)
                await discord_.replied('done')
                await discord_.message('!text', 1)
                await discord_.replied('CommandOnCooldown 1')
                await discord_.slash('slash', 1)
                await discord_.replied('done')
                await discord_.slash('slash', 1)
                await discord_.replied('CommandOnCooldown 1')
            for bot in bots:
                bot.gates[1].set()
