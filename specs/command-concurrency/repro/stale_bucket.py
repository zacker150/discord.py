"""app_commands.checks.dynamic_cooldown: an entry that expired while something was awaited is still used."""

import asyncio

from discord import app_commands
from fakebot import NOW, finish, make_bot, settle


async def race(slow: str):
    """Second 0 gets a cooldown of 1 second, later uses one of 60 seconds.  `slow` waits for the use of second 10."""
    bot = await make_bot()
    accepted = []
    first, second = asyncio.Event(), asyncio.Event()

    def sent(interaction):
        return int(interaction.created_at.timestamp() - NOW)

    async def key(interaction):
        if slow == 'key' and sent(interaction) == 10:
            await second.wait()
        return 1

    async def factory(interaction):
        if sent(interaction) == 0:
            await first.wait()
            return app_commands.Cooldown(1, 1)
        if slow == 'factory' and sent(interaction) == 10:
            await second.wait()
        return app_commands.Cooldown(1, 60)

    @bot.tree.command(description='x')
    @app_commands.checks.dynamic_cooldown(factory, key=key)
    async def work(interaction):
        accepted.append(sent(interaction))

    for at in (0, 10):
        bot.slash('work', 1, at=NOW + at)
        await settle()
    first.set()
    await settle()
    second.set()
    await settle()
    bot.slash('work', 1, at=NOW + 12)
    await settle()
    print(f'slow {slow}: accepted uses were sent at seconds {accepted}')
    return accepted


async def script() -> bool:
    # A slow factory is right today, because its result replaces the entry.  With a plain setdefault it would be wrong too.
    by_key, by_factory = await race('key'), await race('factory')
    assert by_factory == [0, 10]
    return by_key == [0, 10, 12]


finish(script)
