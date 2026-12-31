"""Command.update in bots that are logged in to the fake Discord of tests/fakes on 127.0.0.1.

The library's own websocket and HTTP code carries everything, so the slash commands are those that Discord got from sync().
"""

from __future__ import annotations

from discord.ext import commands
import pytest

from test_ext_commands_end_to_end import Bot, discord_with, text_and_slash


@text_and_slash
@pytest.mark.parametrize('where', ['before hook', 'callback', 'error handler'])
@pytest.mark.asyncio
async def test_hooks_run_when_a_command_updates_itself(kind, where):
    steps = []
    updating = False
    bot = Bot()

    def step(name):
        steps.append(name)
        if updating and name == where:
            work.update(help='new')

    @bot.hybrid_command()
    async def work(ctx):
        step('callback')
        if where == 'error handler':
            raise ValueError
        await ctx.send('done')

    @work.before_invoke
    async def before(ctx):
        step('before hook')

    @work.after_invoke
    async def after(ctx):
        step('after hook')

    @work.error
    async def on_error(ctx, error):
        step('error handler')

    async with discord_with(bot) as (discord,):
        uses = []
        failure = 'HybridCommandError 1' if kind == 'slash' else 'CommandInvokeError 1'
        answer = failure if where == 'error handler' else 'done'
        for updating in (False, True, False):
            steps.clear()
            discord.invoke(kind, 'work', 1)
            await discord.replied(answer)
            await discord.settled()
            uses.append(steps.copy())
        assert work.help == 'new'
    assert uses[0][:2] == ['before hook', 'callback']
    # A slash use that fails runs no after hook, whether there was an update or not
    assert ('after hook' in uses[0]) == (kind == 'text' or where != 'error handler')
    assert uses[1] == uses[2] == uses[0]


@text_and_slash
@pytest.mark.asyncio
async def test_hooks_of_two_instances_of_a_cog(kind):
    steps = []

    class Database(commands.Cog):
        def __init__(self, name):
            self.name = name

        @commands.hybrid_command()
        async def work(self, ctx):
            steps.append((self.name, 'callback'))
            await ctx.send('done')

        @work.before_invoke
        async def connect(self, ctx):
            steps.append((self.name, 'before'))

        @work.after_invoke
        async def close(self, ctx):
            steps.append((self.name, 'after'))

    cogs = {name: Database(name) for name in ('one', 'two')}
    bots = [Bot(), Bot()]
    for bot, cog in zip(bots, cogs.values()):
        await bot.add_cog(cog)
    async with discord_with(*bots) as discords:
        cogs['one'].work.update(help='new')
        for discord in discords:
            discord.invoke(kind, 'work', 1)
            await discord.replied('done')
            await discord.settled()
    assert cogs['two'].work.help is None
    assert steps == [(name, step) for name in cogs for step in ('before', 'callback', 'after')]
