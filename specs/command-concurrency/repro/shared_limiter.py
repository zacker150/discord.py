"""Two bots, each with its own instance of a cog: a use in one bot limits the other one."""

from discord import app_commands
from discord.ext import commands
from fakebot import finish, make_bot, settle

USER = commands.BucketType.user


class Tools(commands.Cog):
    @commands.command()
    @commands.max_concurrency(1)
    async def slot_below(self, ctx):
        await ctx.bot.body(ctx)

    @commands.max_concurrency(1)
    @commands.command()
    async def slot_above(self, ctx):
        await ctx.bot.body(ctx)

    @commands.command()
    @commands.cooldown(1, 60, USER)
    async def user_below(self, ctx):
        ctx.bot.order.append(ctx.author.id)

    @commands.cooldown(1, 60, USER)
    @commands.command()
    async def user_above(self, ctx):
        ctx.bot.order.append(ctx.author.id)

    @commands.command()
    @commands.cooldown(1, 60)
    async def global_below(self, ctx):
        ctx.bot.order.append(ctx.author.id)

    @commands.cooldown(1, 60)
    @commands.command()
    async def global_above(self, ctx):
        ctx.bot.order.append(ctx.author.id)

    @app_commands.command(description='x')
    @app_commands.checks.cooldown(1, 60)
    async def app(self, interaction):
        interaction.client.order.append(interaction.user.id)


async def script() -> bool:
    refused = []
    for name in ('slot_below', 'slot_above', 'user_below', 'user_above', 'global_below', 'global_above', 'app'):
        first, second = await make_bot(), await make_bot()
        for bot in (first, second):
            await bot.add_cog(Tools())
            if name == 'app':
                bot.slash(name, 1)
            else:
                bot.message('!' + name, 1)
            await settle()
        print(f'{name:13} first bot: runs {first.order}, second bot: runs {second.order}')
        if not second.order:
            refused.append(name)
        for bot in (first, second):
            for user in list(bot.running):
                bot.finish(user)
        await settle()
    return refused == ['slot_below', 'user_below', 'global_below', 'global_above', 'app']


finish(script)
