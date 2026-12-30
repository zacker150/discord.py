"""Things that look like bugs but are documented, and the known limits that stay. All pass with and without the patch."""

from __future__ import annotations

import asyncio
import sys

import pytest

from discord import app_commands
from discord.ext import commands

sys.path.insert(0, __file__.rpartition('repro')[0] + 'repro')
from repro_lifecycle import GUILD, TWO_COGS, bot, cancel, ext, gates, leftovers, outcome  # noqa: E402, F401

pytestmark = pytest.mark.asyncio


async def test_cancelled_teardown_still_unloads(bot, ext, gates):
    gates.hold = {'teardown'}
    ext('lcx_a.py', TWO_COGS.format(version=1))
    await bot.load_extension('lcx_a')
    task = asyncio.create_task(bot.unload_extension('lcx_a'))
    await gates.until('teardown')
    await cancel(task)
    assert task.cancelled() and leftovers(bot, 'lcx_a') == {}


async def test_remove_cog_needs_the_guild_that_add_cog_got(bot, gates):
    class Plain(commands.Cog):
        @app_commands.command()
        async def slash(self, interaction): ...

    await bot.add_cog(Plain(), guild=GUILD)
    await bot.remove_cog('Plain')
    assert leftovers(bot) == {'guild app commands': ['slash']}


@pytest.mark.parametrize(
    'source',
    [
        pytest.param(
            """
            @commands.group()
            async def admin(ctx): pass
            @admin.command()
            async def ban(ctx): pass
            async def setup(bot):
                admin.get_command('ban').hidden = True
                bot.add_command(admin)
            """,
            id='setup looks up a subcommand',
        ),
        pytest.param(
            """
            import discord
            admin = app_commands.Group(name='admin', description='...')
            @app_commands.command()
            async def ban(interaction: discord.Interaction): pass
            async def setup(bot):
                admin.add_command(ban)
                bot.tree.add_command(admin)
            """,
            id='setup fills a slash group',
        ),
    ],
)
async def test_limit_setup_that_works_once(bot, ext, gates, source):
    """The roll-back runs setup a second time, on a text group that is empty or a slash group that isn't."""
    ext('lcx_a.py', source)
    await bot.load_extension('lcx_a')
    ext('lcx_a.py', 'raise RuntimeError')
    assert await outcome(bot.reload_extension('lcx_a')) in ('AttributeError', 'CommandAlreadyRegistered')
    assert leftovers(bot, 'lcx_a') == {}


async def test_override_is_not_undone(bot, gates):
    class Same(commands.Cog):
        async def cog_load(self):
            if gates.fail:
                raise RuntimeError

    await bot.add_cog(Same())
    gates.fail.add('load')
    assert await outcome(bot.add_cog(Same(), override=True)) == 'RuntimeError'
    assert leftovers(bot) == {}


async def test_limit_close_does_not_stop_a_load(bot, ext, gates):
    """A load that is in progress when close is called goes on, and its extension stays loaded."""
    gates.hold = {'load'}
    ext('lcx_a.py', TWO_COGS.format(version=1))
    task = asyncio.create_task(bot.load_extension('lcx_a'))
    await gates.until('one.load')
    await asyncio.wait_for(bot.close(), 5)
    gates.release('one.load')
    gates.release('two.load')
    await task
    assert list(bot.extensions) == ['lcx_a']


async def test_limit_a_hook_that_raises_cancelled_error_stops_close(bot, gates):
    """cog_unload cancels its own task and awaits it without catching CancelledError."""

    class Worker(commands.Cog):
        async def cog_load(self):
            self.task = asyncio.create_task(asyncio.sleep(3600))
            await asyncio.sleep(0)

        async def cog_unload(self):
            self.task.cancel()
            await self.task

    await bot.add_cog(Worker())
    assert await outcome(bot.close()) == 'CancelledError'
    assert not bot.is_closed()
    await bot.close()
    assert bot.is_closed()


async def test_limit_a_loop_of_the_module_can_break_the_roll_back(bot, ext, gates):
    """teardown cancels the loop, and the old setup starts it before it could end. The new file fails at once."""
    source = """
        from discord.ext import tasks
        @tasks.loop(hours=1)
        async def ticker(): pass
        async def setup(bot): ticker.start()
        async def teardown(bot): ticker.cancel()
        """
    ext('lcx_a.py', source)
    await bot.load_extension('lcx_a')
    await asyncio.sleep(0)
    ext('lcx_a.py', 'raise RuntimeError')
    with pytest.raises(RuntimeError, match='already launched'):
        await bot.reload_extension('lcx_a')
    assert not bot.extensions
