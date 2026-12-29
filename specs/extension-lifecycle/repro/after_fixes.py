"""Challenges to the fixes in ../fixes.patch: user code that calls back into the bot, overrides, second cancellations.

Run it on a checkout that has the patch. These also describe what must keep working, so many of them pass without it.
"""

from __future__ import annotations

import asyncio
import functools
import gc
import sys
import weakref

import pytest

from discord import app_commands
from discord.ext import commands

sys.path.insert(0, __file__.rpartition('repro')[0] + 'repro')
from repro_lifecycle import GUILD, TWO_COGS, bot, cancel, ext, gates, leftovers, outcome  # noqa: E402, F401
import discord  # noqa: E402

pytestmark = pytest.mark.asyncio

EMPTY = 'async def setup(bot): pass\n'


def finish(awaitable):
    """Nothing here may wait forever."""
    return asyncio.wait_for(awaitable, 5)


# ---- user code that calls back into the bot


async def test_setup_and_teardown_use_other_extensions(bot, ext, gates):
    ext('lcx_b.py', EMPTY)
    ext('lcx_c.py', EMPTY)
    ext(
        'lcx_a.py',
        """
        async def setup(bot):
            await bot.load_extension('lcx_b')
            await bot.reload_extension('lcx_c')
        async def teardown(bot):
            await bot.reload_extension('lcx_c')
            await bot.unload_extension('lcx_b')
        """,
    )
    await bot.load_extension('lcx_c')
    await finish(bot.load_extension('lcx_a'))
    assert sorted(bot.extensions) == ['lcx_a', 'lcx_b', 'lcx_c']
    await finish(bot.reload_extension('lcx_a'))
    assert sorted(bot.extensions) == ['lcx_a', 'lcx_b', 'lcx_c']
    await finish(bot.unload_extension('lcx_a'))
    assert sorted(bot.extensions) == ['lcx_c']


async def test_command_reloads_its_own_extension(bot, ext, gates):
    source = """
        VERSION = {}
        class Admin(commands.Cog):
            @commands.command()
            async def update(self, ctx):
                await ctx.reload_extension('lcx_a')
                gates.log.append('done')
        async def setup(bot): await bot.add_cog(Admin())
        """
    ext('lcx_a.py', source.format(1))
    await bot.load_extension('lcx_a')
    ext('lcx_a.py', source.format(2))
    command = bot.get_command('update')
    await finish(command.callback(command.cog, bot))
    assert gates.log == ['done']
    assert bot.extensions['lcx_a'].VERSION == 2


async def test_own_name_is_refused_not_awaited(bot, ext, gates):
    ext(
        'lcx_a.py',
        """
        async def attempt(where, awaitable):
            try: await awaitable
            except Exception as e: gates.log.append((where, type(e).__name__))
            else: gates.log.append((where, 'ok'))
        class One(commands.Cog):
            def __init__(self, bot): self.bot = bot
            async def cog_load(self):
                await attempt('cog_load', self.bot.unload_extension('lcx_a'))
                await attempt('cog_load', self.bot.add_cog(One(self.bot)))
                await attempt('cog_load', self.bot.remove_cog('One'))
            async def cog_unload(self): await attempt('cog_unload', self.bot.unload_extension('lcx_a'))
        async def setup(bot):
            await attempt('setup', bot.load_extension('lcx_a'))
            await bot.add_cog(One(bot))
        async def teardown(bot): await attempt('teardown', bot.reload_extension('lcx_a'))
        """,
    )
    await finish(bot.load_extension('lcx_a'))
    await finish(bot.unload_extension('lcx_a'))
    assert leftovers(bot, 'lcx_a') == {}
    assert gates.log == [
        ('setup', 'ExtensionAlreadyLoaded'),
        ('cog_load', 'ExtensionNotLoaded'),
        ('cog_load', 'ClientException'),
        ('cog_load', 'ok'),
        ('cog_unload', 'ExtensionNotLoaded'),
        ('teardown', 'ExtensionNotLoaded'),
    ]


@pytest.mark.parametrize('where', ['one.load', 'one.unload', 'teardown'])
async def test_close_while_an_operation_is_stuck(bot, ext, gates, where):
    gates.hold = set()
    ext('lcx_a.py', TWO_COGS.format(version=1))
    ext('lcx_b.py', 'async def setup(bot): pass\nasync def teardown(bot): gates.log.append("b")\n')
    await bot.load_extension('lcx_a')
    await bot.load_extension('lcx_b')
    gates.hold = {where.rpartition('.')[2]}
    task = asyncio.create_task(bot.reload_extension('lcx_a'))
    await gates.until(where)
    gates.hold = set()
    await finish(bot.close())
    assert bot.is_closed()
    assert 'b' in gates.log
    assert not task.done()
    await cancel(task)


# ---- subclasses


async def test_load_override_that_awaits_first(ext, gates):
    """An outsider can't take the name while the override of a reload waits, even in a helper task."""

    class Bot(commands.Bot):
        async def load_extension(self, name, *, package=None):
            if gates.hold:
                await gates.wait('override')
            await asyncio.wait_for(asyncio.ensure_future(super().load_extension(name, package=package)), 5)

    gates.hold = set()
    bot = Bot('!', intents=discord.Intents.none(), help_command=None)
    ext('lcx_a.py', TWO_COGS.format(version=1))
    await bot.load_extension('lcx_a')
    before = leftovers(bot, 'lcx_a')
    ext('lcx_a.py', TWO_COGS.format(version=2))
    gates.hold = {'override'}
    task = asyncio.create_task(bot.reload_extension('lcx_a'))
    await gates.until('override')
    assert await outcome(commands.Bot.load_extension(bot, 'lcx_a')) == 'ExtensionAlreadyLoaded'
    gates.hold = set()
    gates.release('override')
    await task
    assert bot.extensions['lcx_a'].VERSION == 2
    assert leftovers(bot, 'lcx_a') == before


async def test_load_override_that_fails_last(ext, gates):
    class Bot(commands.Bot):
        async def load_extension(self, name, *, package=None):
            await super().load_extension(name, package=package)
            if gates.fail:
                raise RuntimeError('after the load')

    gates.hold = set()
    bot = Bot('!', intents=discord.Intents.none(), help_command=None)
    ext('lcx_a.py', TWO_COGS.format(version=1))
    await bot.load_extension('lcx_a')
    before = leftovers(bot, 'lcx_a')
    ext('lcx_a.py', TWO_COGS.format(version=2))
    gates.fail.add('load')
    assert await outcome(bot.reload_extension('lcx_a')) == 'RuntimeError'
    assert bot.extensions['lcx_a'].VERSION == 1
    assert leftovers(bot, 'lcx_a') == before


async def test_cog_overrides_are_called_and_may_fail(ext, gates):
    class Bot(commands.Bot):
        async def add_cog(self, cog, /, **kwargs):
            gates.log.append(f'add {cog.qualified_name}')
            await super().add_cog(cog, **kwargs)

        async def remove_cog(self, name, /, **kwargs):
            gates.log.append(f'remove {name}')
            cog = await super().remove_cog(name, **kwargs)
            if gates.fail:
                raise RuntimeError(name)
            return cog

    gates.hold = set()
    bot = Bot('!', intents=discord.Intents.none(), help_command=None)
    ext('lcx_a.py', TWO_COGS.format(version=1))
    await bot.load_extension('lcx_a')
    gates.fail.add('remove')
    with pytest.raises(RuntimeError, match='One'):
        await bot.unload_extension('lcx_a')
    assert gates.log == ['add One', 'add Two', 'remove One', 'remove Two']
    assert leftovers(bot, 'lcx_a') == {}


async def test_sync_hooks(bot, gates):
    class Sync(commands.Cog):
        def cog_load(self):
            gates.log.append('load')

        def cog_unload(self):
            gates.log.append('unload')
            raise RuntimeError('ignored')

        @commands.command()
        async def taken(self, ctx): ...

    await bot.add_cog(Sync())
    await bot.remove_cog('Sync')
    bot.command(name='taken')(lambda_command)
    assert await outcome(bot.add_cog(Sync())) == 'CommandRegistrationError'
    assert gates.log == ['load', 'unload'] * 2
    assert leftovers(bot) == {'commands': ['taken']}


async def lambda_command(ctx): ...


# ---- cancellation


@pytest.mark.parametrize('second', ['one.unload', 'teardown'])
async def test_second_cancel_during_clean_up(bot, ext, gates, second):
    gates.hold = {'load', second.rpartition('.')[2]}
    ext('lcx_a.py', TWO_COGS.format(version=1))
    task = asyncio.create_task(bot.load_extension('lcx_a'))
    await gates.until('one.load')
    gates.release('one.load')
    await gates.until('two.load')
    task.cancel()
    await gates.until(second)
    await cancel(task)
    assert task.cancelled()
    assert leftovers(bot, 'lcx_a') == {}
    gates.hold = set()
    await bot.load_extension('lcx_a')


async def test_cancel_during_the_clean_up_of_a_failure(bot, ext, gates):
    ext(
        'lcx_a.py',
        """
        async def setup(bot): raise RuntimeError
        async def teardown(bot): await gates.wait('teardown')
        """,
    )
    task = asyncio.create_task(bot.load_extension('lcx_a'))
    await gates.until('teardown')
    await cancel(task)
    assert task.cancelled()
    assert leftovers(bot, 'lcx_a') == {}


@pytest.mark.parametrize('end', ['cancel', 'fail', 'ok'])
async def test_cancel_during_roll_back(bot, ext, gates, end):
    """The new setup is cancelled. The old one is then cancelled too, or fails, or works."""
    source = """
        VERSION = {}
        class One(commands.Cog): pass
        async def setup(bot):
            await bot.add_cog(One())
            if gates.hold:
                await gates.wait(f'setup {{VERSION}}')
                if gates.fail: raise RuntimeError
        async def teardown(bot): raise RuntimeError
        """
    gates.hold = set()
    ext('lcx_a.py', source.format(1))
    await bot.load_extension('lcx_a')
    before = leftovers(bot, 'lcx_a')
    ext('lcx_a.py', source.format(2))
    gates.hold = {'setup'}
    task = asyncio.create_task(bot.reload_extension('lcx_a'))
    await gates.until('setup 2')
    task.cancel()
    await gates.until('setup 1')
    if end == 'fail':
        gates.fail.add('setup')
    if end == 'cancel':
        task.cancel()
    gates.release('setup 1')
    await asyncio.wait([task])
    assert task.cancelled()
    assert leftovers(bot, 'lcx_a') == (before if end == 'ok' else {})
    # the name is free again
    gates.hold = set()
    gates.fail.clear()
    if end != 'ok':
        await bot.load_extension('lcx_a')
    await bot.reload_extension('lcx_a')
    assert leftovers(bot, 'lcx_a') == before


# ---- modules


async def test_nested_extension_keeps_its_modules(bot, ext, gates):
    ext('lcx_p/__init__.py', 'from . import tool\nVALUE = tool.VALUE\nasync def setup(bot): pass\n')
    ext('lcx_p/tool.py', 'VALUE = 1\n')
    ext('lcx_p/child/__init__.py', 'from . import part\n' + EMPTY)
    ext('lcx_p/child/part.py', '')
    await bot.load_extension('lcx_p')
    await bot.load_extension('lcx_p.child')
    child, part = sys.modules['lcx_p.child'], sys.modules['lcx_p.child.part']
    ext('lcx_p/tool.py', 'VALUE = 2\n')
    await bot.reload_extension('lcx_p')
    assert bot.extensions['lcx_p'].VALUE == 2
    assert (sys.modules['lcx_p.child'], sys.modules['lcx_p.child.part']) == (child, part)
    await bot.unload_extension('lcx_p')
    assert leftovers(bot, 'lcx_p')['modules'] == ['lcx_p.child', 'lcx_p.child.part']
    await bot.unload_extension('lcx_p.child')
    assert leftovers(bot, 'lcx_p') == {}


async def test_unloading_drops_a_submodule_that_is_no_extension(bot, ext, gates):
    ext('lcx_p/__init__.py', 'async def setup(bot):\n    from .cog import C\n    await bot.add_cog(C())\n')
    ext('lcx_p/cog.py', 'class C(commands.Cog):\n    version = 1\n')
    await bot.load_extension('lcx_p')
    ext('lcx_p/cog.py', 'class C(commands.Cog):\n    version = 2\n')
    await bot.reload_extension('lcx_p')
    assert bot.cogs['C'].version == 2
    await bot.unload_extension('lcx_p')
    assert leftovers(bot, 'lcx_p') == {}


@pytest.mark.parametrize('failure', ['raise RuntimeError', '', 'async def setup(bot): raise RuntimeError'])
async def test_failed_load_keeps_what_was_imported_before(bot, ext, gates, failure):
    import importlib

    ext('lcx_p/__init__.py', '')
    ext('lcx_p/tool.py', '')
    tool = importlib.import_module('lcx_p.tool')
    package = sys.modules['lcx_p']
    ext('lcx_p/__init__.py', failure)
    assert await outcome(bot.load_extension('lcx_p')) in ('ExtensionFailed', 'NoEntryPointError')
    assert (sys.modules.get('lcx_p'), sys.modules.get('lcx_p.tool')) == (package, tool)


@pytest.mark.parametrize('how', ['unload', 'fail', 'cancel'])
async def test_modules_and_cogs_are_collected(bot, ext, gates, how):
    gates.hold = set()
    ext('lcx_a.py', TWO_COGS.format(version=1))
    refs = []
    original = bot.add_cog

    async def add_cog(cog, **kwargs):
        refs.extend((weakref.ref(cog), weakref.ref(sys.modules[cog.__module__])))
        await original(cog, **kwargs)

    bot.add_cog = add_cog
    if how == 'unload':
        await bot.load_extension('lcx_a')
        await bot.reload_extension('lcx_a')
        await bot.unload_extension('lcx_a')
    elif how == 'fail':
        bot.command(name='two')(lambda_command)
        await outcome(bot.load_extension('lcx_a'))
    else:
        gates.hold = {'load'}
        task = asyncio.create_task(bot.load_extension('lcx_a'))
        await gates.until('one.load')
        await cancel(task)
        del task
    await asyncio.sleep(0)
    gc.collect()
    assert refs and [ref() for ref in refs] == [None] * len(refs)


# ---- slash commands


async def test_guild_arguments_are_mirrored(bot, gates):
    other = discord.Object(id=2)

    @app_commands.guilds(other)
    class Group(commands.GroupCog, name='group'):
        @app_commands.command()
        async def sub(self, interaction): ...

    class Plain(commands.Cog):
        @app_commands.command()
        async def slash(self, interaction): ...

    for cls, kwargs in [
        (Group, {}),
        (Group, {'guild': GUILD}),
        (Group, {'guilds': [GUILD, other]}),
        (Group, {'guild': None}),
    ]:
        await bot.add_cog(cls(), **kwargs)
        await bot.remove_cog('group', **kwargs)
        assert leftovers(bot) == {} and not bot.tree.get_commands(guild=other)
    await bot.add_cog(Plain(), guild=GUILD)
    assert leftovers(bot)['guild app commands'] == ['slash']
    assert await outcome(bot.remove_cog('Plain', guild=GUILD, guilds=[GUILD])) == 'TypeError'
    assert 'Plain' in bot.cogs
    await bot.remove_cog('Plain', guild=GUILD)
    assert leftovers(bot) == {}


async def test_hybrid_group_cog(bot, gates):
    class Mixed(commands.GroupCog, group_name='mixed'):
        @commands.hybrid_command(aliases=['h'])
        async def hybrid(self, ctx): ...

        @commands.hybrid_group()
        async def nested(self, ctx): ...

        @nested.command()
        async def inner(self, ctx): ...

    await bot.add_cog(Mixed())
    assert leftovers(bot) == {'cogs': ['Mixed'], 'commands': ['h', 'hybrid', 'nested'], 'global app commands': ['mixed']}
    await bot.remove_cog('Mixed')
    assert leftovers(bot) == {}


async def test_removing_a_cog_keeps_the_command_that_overrode_its_own(bot, gates):
    class First(commands.Cog):
        @app_commands.command()
        async def slash(self, interaction): ...

    class Second(commands.Cog):
        @app_commands.command()
        async def slash(self, interaction): ...

    await bot.add_cog(First())
    second = Second()
    await bot.add_cog(second, override=True)
    await bot.remove_cog('First')
    assert bot.tree.get_command('slash') is second.slash


async def test_removing_an_alias_keeps_the_slash_command_of_that_name(bot, gates):
    @bot.hybrid_command(aliases=['short'])
    async def long(ctx): ...

    @bot.tree.command()
    async def short(interaction): ...

    bot.remove_command('short')
    assert bot.tree.get_command('short') is short
