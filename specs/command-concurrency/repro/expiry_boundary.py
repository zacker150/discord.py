"""cooldown(1, 60): of the messages sent exactly when the cooldown ends, one should be accepted.

ext.commands accepts all of them, app_commands none ("Try again in 0.00s").
"""

from discord import app_commands
from discord.ext import commands
from fakebot import NOW, finish, make_bot, settle


async def script() -> bool:
    bot = await make_bot()
    accepted, accepted_slash = [], []

    @bot.command()
    @commands.cooldown(1, 60, commands.BucketType.guild)
    async def work(ctx):
        accepted.append(int(ctx.message.created_at.timestamp() - NOW))

    @bot.tree.command(description='x')
    @app_commands.checks.cooldown(1, 60, key=None)
    async def slash(interaction):
        accepted_slash.append(int(interaction.created_at.timestamp() - NOW))

    @slash.error
    async def refused(interaction, error):
        print('app_commands, sent at', int(interaction.created_at.timestamp() - NOW), error)

    for author, at in enumerate((0, 59, 60, 60, 60, 61), 1):
        bot.message('!work', author, at=NOW + at)
        bot.slash('slash', author, at=NOW + at)
        await settle()
    print('accepted messages were sent at seconds', accepted, 'and with app_commands at', accepted_slash)
    return accepted == [0, 60, 60, 60, 61] and accepted_slash == [0, 61]


finish(script)
