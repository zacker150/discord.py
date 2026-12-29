"""app_commands.checks.dynamic_cooldown with a coroutine: simultaneous uses each get a cooldown of their own."""

import asyncio

from discord import app_commands
from fakebot import finish, make_bot, settle


async def script() -> bool:
    bot = await make_bot()
    accepted = []

    async def look_up(interaction):
        await asyncio.sleep(0.01)  # for example a database lookup
        return app_commands.Cooldown(1, 60)

    @bot.tree.command(description='x')
    @app_commands.checks.dynamic_cooldown(look_up)
    async def work(interaction):
        accepted.append(interaction.user.id)

    for _ in range(5):
        bot.slash('work', 1)
    await asyncio.sleep(0.2)
    await settle()
    print('uses accepted at the same time by a cooldown of 1 per 60 seconds:', len(accepted))
    return len(accepted) == 5


finish(script)
