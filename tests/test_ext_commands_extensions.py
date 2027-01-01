"""Loading, unloading and reloading extensions, also if something fails, is cancelled, or happens at the same time."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import importlib
import sys
import weakref

import pytest

from discord.ext import commands

from extension_files import bot, cancel, ext, finish, gates, make_bot, names, outcome, registered  # noqa: F401
from fakes.clock import settle, wall
from limits_application import BOT, Application, World

pytestmark = pytest.mark.asyncio

EMPTY = 'async def setup(bot): pass\n'

# Its hooks wait at a gate if the test holds them
TWO_COGS = """
VERSION = {version}
class One(commands.Cog):
    async def cog_load(self):
        if 'load' in gates.hold: await gates.wait('one.load')
    async def cog_unload(self):
        if 'unload' in gates.hold: await gates.wait('one.unload')
    @commands.Cog.listener()
    async def on_one(self): pass
class Two(commands.Cog):
    async def cog_load(self):
        if 'load' in gates.hold: await gates.wait('two.load')
    @commands.command()
    async def two(self, ctx): pass
async def setup(bot):
    await bot.add_cog(One())
    await bot.add_cog(Two())
async def teardown(bot):
    if 'teardown' in gates.hold: await gates.wait('teardown')
"""


async def test_load_reload_and_unload(bot, ext):
    ext('ext_a.py', TWO_COGS.format(version=1))
    await bot.load_extension('ext_a')
    ext('ext_a.py', TWO_COGS.format(version=2))
    await bot.reload_extension('ext_a')
    assert bot.extensions['ext_a'].VERSION == 2
    assert sorted(bot.cogs) == ['One', 'Two']
    await bot.unload_extension('ext_a')
    assert registered(bot, 'ext_a') == {}


async def test_failed_reload_brings_the_old_version_back(bot, ext):
    ext('ext_a.py', TWO_COGS.format(version=1))
    await bot.load_extension('ext_a')
    before = registered(bot, 'ext_a')
    ext('ext_a.py', TWO_COGS.format(version=2) + '\nraise RuntimeError\n')
    for _ in range(2):
        assert await outcome(bot.reload_extension('ext_a')) == 'ExtensionFailed'
        assert bot.extensions['ext_a'].VERSION == 1
        assert registered(bot, 'ext_a') == before


async def test_setup_and_teardown_use_other_extensions(bot, ext):
    ext('ext_b.py', EMPTY)
    ext('ext_c.py', EMPTY)
    ext(
        'ext_a.py',
        """
        async def setup(bot):
            await bot.load_extension('ext_b')
            await bot.reload_extension('ext_c')
        async def teardown(bot):
            await bot.reload_extension('ext_c')
            await bot.unload_extension('ext_b')
        """,
    )
    await bot.load_extension('ext_c')
    await finish(bot.load_extension('ext_a'))
    assert sorted(bot.extensions) == ['ext_a', 'ext_b', 'ext_c']
    await finish(bot.reload_extension('ext_a'))
    assert sorted(bot.extensions) == ['ext_a', 'ext_b', 'ext_c']
    await finish(bot.unload_extension('ext_a'))
    assert sorted(bot.extensions) == ['ext_c']


# ---- two operations on one extension


async def test_second_load_is_refused(bot, ext, gates):
    gates.hold = {'load'}
    ext('ext_a.py', TWO_COGS.format(version=1))
    first = await gates.start(bot.load_extension('ext_a'))
    second = await gates.start(bot.load_extension('ext_a'))
    gates.release('one.load')
    gates.release('two.load')
    assert [await outcome(first), await outcome(second)] == ['ok', 'ExtensionAlreadyLoaded']
    assert (sorted(bot.cogs), list(bot.extensions)) == (['One', 'Two'], ['ext_a'])


async def test_second_reload_is_refused(bot, ext, gates):
    """If it failed, it would bring back the version from before the first one."""
    ext('ext_a.py', TWO_COGS.format(version=1))
    await bot.load_extension('ext_a')
    before = registered(bot, 'ext_a')
    ext('ext_a.py', TWO_COGS.format(version=2))
    gates.hold = {'unload'}
    first = await gates.start(bot.reload_extension('ext_a'))
    gates.hold = {'teardown'}
    second = await gates.start(bot.reload_extension('ext_a'))
    gates.hold = set()
    gates.release('one.unload')
    results = [await outcome(first)]
    gates.release('teardown')
    results.append(await outcome(second))
    assert results == ['ok', 'ExtensionNotLoaded']
    assert bot.extensions['ext_a'].VERSION == 2
    assert registered(bot, 'ext_a') == before


async def test_second_unload_is_refused(bot, ext, gates):
    """If it ended late, it would take away what was loaded meanwhile."""
    gates.hold = {'teardown'}
    ext('ext_a.py', TWO_COGS.format(version=1))
    await bot.load_extension('ext_a')
    before = registered(bot, 'ext_a')
    first = await gates.start(bot.unload_extension('ext_a'))
    gates.close('teardown')
    second = await gates.start(bot.unload_extension('ext_a'))
    await finish(first)
    await bot.load_extension('ext_a')
    gates.release('teardown')
    assert await outcome(second) == 'ExtensionNotLoaded'
    assert registered(bot, 'ext_a') == before


@pytest.mark.parametrize('where', ['one.load', 'one.unload'])
async def test_refusal_says_why(bot, ext, gates, where):
    ext('ext_a.py', TWO_COGS.format(version=1))
    await bot.load_extension('ext_a')
    gates.hold = {where.partition('.')[2]}
    task = await gates.start(bot.reload_extension('ext_a'))
    for method, error in [
        (bot.load_extension, commands.ExtensionAlreadyLoaded),
        (bot.unload_extension, commands.ExtensionNotLoaded),
        (bot.reload_extension, commands.ExtensionNotLoaded),
    ]:
        with pytest.raises(error, match="'ext_a' is still being loaded, unloaded or reloaded") as info:
            await finish(method('ext_a'))
        assert info.value.name == 'ext_a'
    await cancel(task)
    with pytest.raises(commands.ExtensionNotLoaded, match='has not been loaded'):
        await bot.unload_extension('ext_a')


async def test_refusal_has_no_mention(bot, ext, gates):
    """Like the other messages of ExtensionError."""
    ext('ext_@everyone.py', "async def setup(bot): await gates.wait('setup')\n")
    task = await gates.start(bot.load_extension('ext_@everyone'))
    with pytest.raises(commands.ExtensionAlreadyLoaded, match='is still being loaded') as info:
        await finish(bot.load_extension('ext_@everyone'))
    assert '@everyone' not in str(info.value)
    assert info.value.name == 'ext_@everyone'
    await cancel(task)


async def test_extension_may_not_use_its_own_name(bot, ext, gates):
    """It would wait for itself, so it is refused at once."""
    ext(
        'ext_a.py',
        """
        async def attempt(where, awaitable):
            gates.calls += 1
            if gates.calls > 20: return awaitable.close()  # it would never end
            try: await awaitable
            except Exception as e: gates.log.append((where, type(e).__name__))
            else: gates.log.append((where, 'ok'))
        class One(commands.Cog):
            def __init__(self, bot): self.bot = bot
            async def cog_load(self): await attempt('cog_load', self.bot.unload_extension('ext_a'))
            async def cog_unload(self): await attempt('cog_unload', self.bot.unload_extension('ext_a'))
        async def setup(bot):
            await attempt('setup', bot.load_extension('ext_a'))
            await bot.add_cog(One(bot))
        async def teardown(bot): await attempt('teardown', bot.reload_extension('ext_a'))
        """,
    )
    await finish(bot.load_extension('ext_a'))
    await finish(bot.unload_extension('ext_a'))
    assert registered(bot, 'ext_a') == {}
    assert gates.log == [
        ('setup', 'ExtensionAlreadyLoaded'),
        ('cog_load', 'ExtensionNotLoaded'),
        ('cog_unload', 'ExtensionNotLoaded'),
        ('teardown', 'ExtensionNotLoaded'),
    ]


async def test_cog_may_not_add_itself_while_it_is_added(bot, ext, gates):
    ext(
        'ext_a.py',
        """
        class One(commands.Cog):
            def __init__(self, bot): self.bot = bot
            async def cog_load(self):
                gates.calls += 1
                if gates.calls > 5: return  # it would never end
                try: await self.bot.add_cog(One(self.bot))
                except Exception as e: gates.log.append(type(e).__name__)
        async def setup(bot): await bot.add_cog(One(bot))
        """,
    )
    await bot.load_extension('ext_a')
    assert gates.log == ['ClientException']
    await bot.unload_extension('ext_a')
    assert registered(bot, 'ext_a') == {}


async def test_setup_may_not_load_its_own_name_during_a_reload(bot, ext, gates):
    ext('ext_a.py', EMPTY)
    await bot.load_extension('ext_a')
    ext(
        'ext_a.py',
        """
        async def setup(bot):
            gates.calls += 1
            if gates.calls > 5: return  # it would never end
            try: await bot.load_extension('ext_a')
            except commands.ExtensionAlreadyLoaded as e: gates.log.append(str(e))
            else: gates.log.append('loaded twice')
        """,
    )
    await bot.reload_extension('ext_a')
    assert gates.log == ["Extension 'ext_a' is still being loaded, unloaded or reloaded."]


async def test_command_reloads_its_own_extension(bot, ext, gates):
    source = """
        VERSION = {}
        class Admin(commands.Cog):
            @commands.command()
            async def update(self, ctx):
                await ctx.reload_extension('ext_a')
                gates.log.append('done')
        async def setup(bot): await bot.add_cog(Admin())
        """
    ext('ext_a.py', source.format(1))
    await bot.load_extension('ext_a')
    ext('ext_a.py', source.format(2))
    command = bot.get_command('update')
    await finish(command.callback(command.cog, bot))
    assert gates.log == ['done']
    assert bot.extensions['ext_a'].VERSION == 2


@pytest.mark.parametrize('where', ['one.load', 'one.unload', 'teardown'])
async def test_close_while_an_operation_is_stuck(bot, ext, gates, where):
    ext('ext_a.py', TWO_COGS.format(version=1))
    ext('ext_b.py', 'async def setup(bot): pass\nasync def teardown(bot): gates.log.append("b")\n')
    await bot.load_extension('ext_a')
    await bot.load_extension('ext_b')
    gates.hold = {where.rpartition('.')[2]}
    task = await gates.start(bot.reload_extension('ext_a'))
    gates.hold = set()
    await finish(bot.close())
    assert bot.is_closed()
    assert 'b' in gates.log
    assert not task.done()
    await cancel(task)


async def test_close_does_not_stop_a_load(bot, ext, gates):
    """A load that is in progress goes on, and its extension stays loaded."""
    gates.hold = {'load'}
    ext('ext_a.py', TWO_COGS.format(version=1))
    task = await gates.start(bot.load_extension('ext_a'))
    await finish(bot.close())
    gates.release('one.load')
    gates.release('two.load')
    await finish(task)
    assert list(bot.extensions) == ['ext_a']


async def test_override_of_load_extension_that_waits_first(ext, gates):
    """Nobody else can take the name while the override of a reload waits, even if it uses another task."""

    class Bot(commands.Bot):
        async def load_extension(self, name, *, package=None):
            if gates.hold:
                await gates.wait('override')
            await finish(asyncio.ensure_future(super().load_extension(name, package=package)))

    bot = make_bot(Bot)
    ext('ext_a.py', TWO_COGS.format(version=1))
    await bot.load_extension('ext_a')
    before = registered(bot, 'ext_a')
    ext('ext_a.py', TWO_COGS.format(version=2))
    gates.hold = {'override'}
    task = await gates.start(bot.reload_extension('ext_a'))
    assert await outcome(commands.Bot.load_extension(bot, 'ext_a')) == 'ExtensionAlreadyLoaded'
    gates.hold = set()
    gates.release('override')
    await finish(task)
    assert bot.extensions['ext_a'].VERSION == 2
    assert registered(bot, 'ext_a') == before


@pytest.mark.parametrize('where', ['one.load', 'one.unload', 'teardown'])
async def test_task_that_never_ends_is_closed(bot, ext, gates, where):
    """When the program ends, Python closes the coroutines that are left, outside of the context of their task."""
    ext('ext_a.py', TWO_COGS.format(version=1))
    await bot.load_extension('ext_a')
    gates.hold = {where.rpartition('.')[2]}
    task = await gates.start(bot.reload_extension('ext_a'))
    task.get_coro().close()  # raises what Python would print
    task.cancel()  # so that asyncio forgets the task, which can not run anymore
    await asyncio.wait([task], timeout=5)
    assert isinstance(task.exception(), RuntimeError)


# ---- a failed reload


async def test_roll_back_forgets_the_submodules_of_the_new_version(bot, ext):
    """The new version has a file that the old one doesn't have, and fails after it was imported."""
    ext('ext_p/__init__.py', EMPTY)
    await bot.load_extension('ext_p')
    before = registered(bot, 'ext_p')
    ext('ext_p/new.py', '')
    ext('ext_p/__init__.py', 'from . import new\nraise RuntimeError\n')
    assert await outcome(bot.reload_extension('ext_p')) == 'ExtensionFailed'
    assert registered(bot, 'ext_p') == before == {'extensions': ['ext_p'], 'modules': ['ext_p']}


async def test_roll_back_uses_the_old_submodules(bot, ext):
    """setup imports a submodule, and the new one is broken."""
    ext('ext_p/__init__.py', 'async def setup(bot):\n    from .core import Core\n    await bot.add_cog(Core())\n')
    ext('ext_p/core.py', 'class Core(commands.Cog):\n    version = 1\n')
    await bot.load_extension('ext_p')
    ext('ext_p/core.py', 'this is a syntax error')
    assert await outcome(bot.reload_extension('ext_p')) == 'ExtensionFailed'
    assert list(bot.extensions) == ['ext_p']
    assert bot.cogs['Core'].version == 1


async def test_roll_back_that_fails_leaves_nothing(bot, ext, gates):
    ext(
        'ext_a.py',
        """
        class One(commands.Cog): pass
        async def setup(bot):
            await bot.add_cog(One())
            if gates.fail: raise RuntimeError('database is down')
        """,
    )
    await bot.load_extension('ext_a')
    gates.fail.add('setup')  # both the new and the old setup now fail
    assert await outcome(bot.reload_extension('ext_a')) == 'RuntimeError'
    assert registered(bot, 'ext_a') == {}
    gates.fail.clear()
    await bot.load_extension('ext_a')


@pytest.mark.parametrize('cause', ['', ' from e'], ids=['context', 'cause'])
async def test_roll_back_that_fails_keeps_all_errors(bot, ext, gates, cause):
    """The error of the old setup, what led to it, why there was a roll-back, and what the caller was handling."""
    source = f"""
        async def setup(bot):
            if gates.fail:
                try: raise RuntimeError('database')
                except RuntimeError as e: raise RuntimeError('old setup'){cause}
        """
    ext('ext_a.py', source)
    await bot.load_extension('ext_a')
    gates.fail.add('setup')
    ext('ext_a.py', "raise RuntimeError('new file')")
    with pytest.raises(RuntimeError) as info:
        try:
            raise RuntimeError('caller')
        except RuntimeError:
            await bot.reload_extension('ext_a')
    message = "Extension 'ext_a' raised an error: RuntimeError: new file"
    assert contexts(info.value) == ['old setup', 'database', message, 'new file', 'caller']


async def test_roll_back_that_is_cancelled_leaves_nothing(bot, ext, gates):
    """The new version fails, and the old setup is cancelled."""
    ext(
        'ext_a.py',
        """
        class One(commands.Cog): pass
        async def setup(bot):
            await bot.add_cog(One())
            if gates.hold: await gates.wait('setup')
        """,
    )
    await bot.load_extension('ext_a')
    ext('ext_a.py', 'raise RuntimeError')
    gates.hold = {'setup'}
    task = await gates.start(bot.reload_extension('ext_a'))
    await cancel(task)
    assert registered(bot, 'ext_a') == {}


async def test_override_of_load_extension_that_fails_last(ext, gates):
    """Then the new version has to go before the old one comes back."""

    class Bot(commands.Bot):
        async def load_extension(self, name, *, package=None):
            await super().load_extension(name, package=package)
            if gates.fail:
                raise RuntimeError('after the load')

    bot = make_bot(Bot)
    ext('ext_a.py', TWO_COGS.format(version=1))
    await bot.load_extension('ext_a')
    before = registered(bot, 'ext_a')
    ext('ext_a.py', TWO_COGS.format(version=2))
    gates.fail.add('load')
    with pytest.raises(RuntimeError, match='after the load'):
        await bot.reload_extension('ext_a')
    assert bot.extensions['ext_a'].VERSION == 1
    assert registered(bot, 'ext_a') == before


async def test_errors_that_the_caller_sees(bot, ext, gates):
    ext('ext_a.py', 'async def setup(bot): pass\nasync def teardown(bot): raise RuntimeError\n')
    await bot.load_extension('ext_a')
    await bot.unload_extension('ext_a')

    ext('ext_b.py', "async def setup(bot):\n    if gates.fail: raise RuntimeError('old')\n")
    await bot.load_extension('ext_b')
    ext('ext_b.py', "async def setup(bot): raise RuntimeError('new')\n")
    gates.fail.add('setup')
    with pytest.raises(RuntimeError, match='old') as info:
        await bot.reload_extension('ext_b')
    # the traceback also shows why there was a roll-back
    assert str(info.value.__context__.original) == 'new'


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
            id='looks up a subcommand',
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
            id='fills a slash group',
        ),
    ],
)
async def test_setup_that_works_only_once_makes_a_roll_back_fail(bot, ext, source):
    """The roll-back runs setup a second time, on a text group that is empty or a slash group that isn't."""
    ext('ext_a.py', source)
    await bot.load_extension('ext_a')
    ext('ext_a.py', 'raise RuntimeError')
    assert await outcome(bot.reload_extension('ext_a')) in ('AttributeError', 'CommandAlreadyRegistered')
    assert registered(bot, 'ext_a') == {}


async def test_loop_of_the_module_can_make_a_roll_back_fail(bot, ext, gates):
    """teardown cancels the loop, and the old setup starts it before it could end. The new file fails at once."""
    ext(
        'ext_a.py',
        """
        from discord.ext import tasks
        @tasks.loop(hours=1)
        async def ticker(): await gates.wait('tick')
        async def setup(bot): ticker.start()
        async def teardown(bot): ticker.cancel()
        """,
    )
    await bot.load_extension('ext_a')
    await gates.until('tick')
    ext('ext_a.py', 'raise RuntimeError')
    with pytest.raises(RuntimeError, match='already launched'):
        await bot.reload_extension('ext_a')
    assert not bot.extensions


# ---- cancellation


async def test_cancelled_unload_is_complete(bot, ext, gates):
    ext('ext_a.py', TWO_COGS.format(version=1))
    for hook in ('unload', 'teardown'):
        await bot.load_extension('ext_a')
        gates.hold = {hook}
        task = await gates.start(bot.unload_extension('ext_a'))
        await cancel(task)
        assert registered(bot, 'ext_a') == {}


async def test_cancelled_load_leaves_nothing(bot, ext, gates):
    gates.hold = {'load'}
    ext('ext_a.py', TWO_COGS.format(version=1))
    task = await gates.start(bot.load_extension('ext_a'))
    gates.release('one.load')
    await gates.until('two.load')
    await cancel(task)
    assert registered(bot, 'ext_a') == {}
    gates.hold = set()
    await bot.load_extension('ext_a')


@pytest.mark.parametrize('where', ['one.unload', 'one.load', 'teardown'])
async def test_cancelled_reload_unloads_the_extension(bot, ext, gates, where):
    """It doesn't run the old setup, since whatever made the new one hang can also hang the old one."""
    ext('ext_a.py', TWO_COGS.format(version=1))
    await bot.load_extension('ext_a')
    gates.hold = {where.rpartition('.')[2]}
    task = await gates.start(bot.reload_extension('ext_a'))
    await cancel(task)
    assert gates.log == [where]
    assert registered(bot, 'ext_a') == {}


async def test_cancellation_during_the_clean_up_of_a_failure(bot, ext, gates):
    ext(
        'ext_a.py',
        """
        async def setup(bot): raise RuntimeError
        async def teardown(bot): await gates.wait('teardown')
        """,
    )
    task = await gates.start(bot.load_extension('ext_a'))
    await cancel(task)
    assert registered(bot, 'ext_a') == {}


@pytest.mark.parametrize('second', ['one.unload', 'teardown'])
async def test_second_cancellation_during_the_clean_up_of_a_load(bot, ext, gates, second):
    gates.hold = {'load', second.rpartition('.')[2]}
    ext('ext_a.py', TWO_COGS.format(version=1))
    task = await gates.start(bot.load_extension('ext_a'))
    gates.release('one.load')
    await gates.until('two.load')
    task.cancel()
    await gates.until(second)
    await cancel(task)
    assert registered(bot, 'ext_a') == {}
    gates.hold = set()
    await bot.load_extension('ext_a')


# Cogs whose cog_unload waits at a gate
WAITING_COGS = """
def waiting(name):
    async def cog_unload(self):
        await gates.wait(name)
        gates.log.append(f'{name} ends')
    return type(name, (commands.Cog,), {'cog_unload': cog_unload, '__module__': __name__})
async def setup(bot):
    for name in NAMES: await bot.add_cog(waiting(name)())
"""


async def test_first_cancellation_ends_one_hook(bot, ext, gates):
    """The hooks after it run to their end. An error of teardown is ignored, as always."""
    ext(
        'ext_a.py',
        "NAMES = ['A', 'B']\n"
        + WAITING_COGS
        + """
async def teardown(bot):
    await gates.wait('teardown')
    gates.log.append('teardown ends')
    raise RuntimeError
""",
    )
    await bot.load_extension('ext_a')
    task = await gates.start(bot.unload_extension('ext_a'))
    task.cancel()
    for name in ('B', 'teardown'):
        await gates.until(name)
        gates.release(name)
    await asyncio.wait([task], timeout=5)
    assert task.cancelled()
    assert gates.log == ['A', 'B', 'B ends', 'teardown', 'teardown ends']
    assert registered(bot, 'ext_a') == {}


async def test_second_cancellation_ends_all_hooks(bot, ext, gates):
    """Every hook waits forever. Each one still begins, so that it can stop its background tasks."""
    ext(
        'ext_p/__init__.py',
        "NAMES = ['A', 'B', 'C']\n" + WAITING_COGS + "async def teardown(bot): await bot.unload_extension('ext_p.child')\n",
    )
    ext('ext_p/child.py', "NAMES = ['D', 'E']\n" + WAITING_COGS + "async def teardown(bot): await gates.wait('teardown')\n")
    await bot.load_extension('ext_p')
    await bot.load_extension('ext_p.child')
    task = await gates.start(bot.unload_extension('ext_p'))
    task.cancel()
    await gates.until('B')
    await cancel(task)
    assert gates.log == ['A', 'B', 'C', 'D', 'E', 'teardown']
    assert registered(bot, 'ext_p') == {}


async def test_second_cancellation_of_a_load_ends_all_hooks(bot, ext, gates):
    """The first one ends setup, and the clean-up has to remember it. Every hook waits forever."""
    ext(
        'ext_a.py',
        "NAMES = ['A', 'B', 'C']\n"
        + WAITING_COGS
        + "    await gates.wait('setup')\nasync def teardown(bot): await gates.wait('teardown')\n",
    )
    task = await gates.start(bot.load_extension('ext_a'))
    await gates.until('setup')
    task.cancel()
    await gates.until('A')
    await cancel(task)
    assert gates.log == ['setup', 'A', 'B', 'C', 'teardown']
    assert registered(bot, 'ext_a') == {}


async def test_second_cancellation_in_another_unload_inside_of_teardown(bot, ext, gates):
    ext('ext_a.py', "NAMES = ['A']\n" + WAITING_COGS + "async def teardown(bot): await bot.unload_extension('ext_b')\n")
    ext('ext_b.py', "NAMES = ['B', 'C', 'D']\n" + WAITING_COGS)
    await bot.load_extension('ext_a')
    await bot.load_extension('ext_b')
    task = await gates.start(bot.unload_extension('ext_a'))
    task.cancel()
    await gates.until('B')
    await cancel(task)
    assert gates.log == ['A', 'B', 'C', 'D']
    assert registered(bot, 'ext_a') == registered(bot, 'ext_b') == {}


async def test_task_that_teardown_awaits_needs_a_third_cancellation(bot, ext, gates):
    """Nobody can tell whether a task is awaited, so it counts only its own cancellations. Every hook waits forever."""
    ext('ext_a.py', "NAMES = ['A']\n" + WAITING_COGS + 'async def teardown(bot): await gates.unload()\n')
    ext('ext_b.py', "NAMES = ['B', 'C', 'D']\n" + WAITING_COGS)
    await bot.load_extension('ext_a')
    await bot.load_extension('ext_b')
    gates.unload = lambda: asyncio.create_task(bot.unload_extension('ext_b'))
    task = await gates.start(bot.unload_extension('ext_a'))
    for name in 'BC':
        task.cancel()
        await gates.until(name)
    assert gates.log == ['A', 'B', 'C']
    await cancel(task)
    assert gates.log == ['A', 'B', 'C', 'D']
    assert registered(bot, 'ext_a') == registered(bot, 'ext_b') == {}


async def test_clean_up_leaves_the_task_as_it_was(bot, ext, gates):
    """The clean-up cancels its own task to interrupt hooks. The caller must not notice."""
    ext('ext_a.py', "NAMES = ['A', 'B', 'C']\n" + WAITING_COGS + "async def teardown(bot): gates.log.append('teardown')\n")
    await bot.load_extension('ext_a')

    async def caller():
        try:
            await bot.unload_extension('ext_a')
        except asyncio.CancelledError:
            gates.calls = getattr(asyncio.current_task(), 'cancelling', lambda: 2)()
            await gates.wait('caller')

    task = await gates.start(caller())
    task.cancel()
    await gates.until('B')
    task.cancel()
    await gates.until('caller')
    gates.release('caller')
    await finish(task)
    assert gates.calls == 2
    assert gates.log == ['A', 'B', 'C', 'teardown', 'caller']


@pytest.mark.skipif(sys.version_info < (3, 11), reason='asyncio can not tell these from real cancellations')
async def test_hooks_that_raise_cancelled_error_do_not_interrupt_others(bot, ext, gates):
    """cog_unload often cancels a task of its own and awaits it."""
    ext(
        'ext_a.py',
        """
        import asyncio
        def worker(name):
            async def cog_load(self):
                self.task = asyncio.create_task(asyncio.Event().wait())
            async def cog_unload(self):
                self.task.cancel()
                await self.task
            return type(name, (commands.Cog,), {'cog_load': cog_load, 'cog_unload': cog_unload, '__module__': __name__})
        async def setup(bot):
            for name in 'ABC': await bot.add_cog(worker(name)())
        async def teardown(bot):
            await gates.wait('teardown')
            gates.log.append('teardown ends')
        """,
    )
    await bot.load_extension('ext_a')
    task = await gates.start(bot.unload_extension('ext_a'))
    gates.release('teardown')
    assert await outcome(task) == 'CancelledError'
    assert gates.log == ['teardown', 'teardown ends']
    assert registered(bot, 'ext_a') == {}


async def test_hook_that_raises_cancelled_error_stops_close(bot, gates):
    """close can't tell this from a cancellation. A second close works."""

    class Worker(commands.Cog):
        async def cog_load(self):
            self.task = asyncio.create_task(gates.wait('worker'))
            await gates.until('worker')

        async def cog_unload(self):
            self.task.cancel()
            await self.task

    await bot.add_cog(Worker())
    assert await outcome(bot.close()) == 'CancelledError'
    assert not bot.is_closed()
    await bot.close()
    assert bot.is_closed()


async def test_task_of_a_hook_has_its_own_cancellations(bot, ext, gates):
    """teardown is cancelled twice and leaves the unload of another extension to a task."""
    ext('ext_a.py', "NAMES = ['A', 'B']\n" + WAITING_COGS + 'async def teardown(bot): gates.unload()\n')
    ext('ext_b.py', "NAMES = ['C', 'D']\n" + WAITING_COGS)
    await bot.load_extension('ext_a')
    await bot.load_extension('ext_b')
    started = []
    gates.unload = lambda: started.append(asyncio.create_task(bot.unload_extension('ext_b')))
    task = await gates.start(bot.unload_extension('ext_a'))
    task.cancel()
    await gates.until('B')
    await cancel(task)
    await gates.until('C')
    started[0].cancel()
    await gates.until('D')
    gates.release('D')
    assert await outcome(started[0]) == 'CancelledError'
    assert gates.log == ['A', 'B', 'C', 'D', 'D ends']


async def test_older_cancellations_do_not_interrupt_hooks(bot, ext, gates):
    """asyncio still counts a task that ignored two cancellations as cancelled twice."""
    ext('ext_a.py', "NAMES = ['A', 'B']\n" + WAITING_COGS)
    await bot.load_extension('ext_a')

    async def caller():
        for name in ('first', 'second'):
            try:
                await gates.wait(name)
            except asyncio.CancelledError:
                pass
        await bot.unload_extension('ext_a')

    task = await gates.start(caller())
    task.cancel()
    await gates.until('second')
    task.cancel()
    for name in 'AB':
        await gates.until(name)
        gates.release(name)
    await finish(task)
    assert gates.log == ['first', 'second', 'A', 'A ends', 'B', 'B ends']
    assert registered(bot, 'ext_a') == {}


@pytest.mark.parametrize('earlier', [0, 1, 2])
async def test_only_cancellations_during_the_unload_count(bot, ext, gates, earlier):
    """The caller ignored some cancellations before. The next one ends one hook, and only the one after that ends the others.

    The second half happens in another unload inside of teardown, which has to know about the first one."""
    ext('ext_a.py', "NAMES = ['A', 'B']\n" + WAITING_COGS + "async def teardown(bot): await bot.unload_extension('ext_b')\n")
    ext('ext_b.py', "NAMES = ['C', 'D', 'E', 'F']\n" + WAITING_COGS)
    await bot.load_extension('ext_a')
    await bot.load_extension('ext_b')

    async def caller():
        for _ in range(earlier):
            asyncio.current_task().cancel()
            try:
                await asyncio.sleep(0)
            except asyncio.CancelledError:
                pass
        await bot.unload_extension('ext_a')

    task = await gates.start(caller())
    task.cancel()
    for name in 'BC':
        await gates.until(name)
        gates.release(name)
    await gates.until('D')
    await cancel(task)
    assert gates.log == ['A', 'B', 'B ends', 'C', 'C ends', 'D', 'E', 'F']
    assert registered(bot, 'ext_a') == registered(bot, 'ext_b') == {}


async def test_overrides_of_add_cog_and_remove_cog_are_called_and_may_fail(ext, gates):
    class Bot(commands.Bot):
        async def add_cog(self, cog, /, **kwargs):
            gates.log.append(f'add {cog.qualified_name}')
            await super().add_cog(cog, **kwargs)

        async def remove_cog(self, name, /, **kwargs):
            gates.log.append(f'remove {name}')
            await super().remove_cog(name, **kwargs)
            raise RuntimeError(name)

    bot = make_bot(Bot)
    ext('ext_a.py', TWO_COGS.format(version=1))
    await bot.load_extension('ext_a')
    with pytest.raises(RuntimeError, match='One'):
        await bot.unload_extension('ext_a')
    assert gates.log == ['add One', 'add Two', 'remove One', 'remove Two']
    assert registered(bot, 'ext_a') == {}


# ---- command groups


# Decorators at module level add the subcommands
GROUPS = """
@commands.group()
async def admin(ctx): pass
@admin.command()
async def ban(ctx): pass
@commands.hybrid_group()
async def mixed(ctx): pass
@mixed.command()
async def sub(ctx): pass
async def setup(bot):
    bot.add_command(admin)
    bot.add_command(mixed)
"""

# setup adds them
FILLED_GROUPS = """
@commands.group()
async def admin(ctx): pass
@commands.command()
async def ban(ctx): pass
@commands.hybrid_group()
async def mixed(ctx): pass
@commands.hybrid_command()
async def sub(ctx): pass
async def setup(bot):
    admin.add_command(ban)
    mixed.add_command(sub)
    bot.add_command(admin)
    bot.add_command(mixed)
"""


def group_tree(bot):
    """Every name and alias of a text command, and every slash command, with the object behind it."""

    def walk(prefix, table):
        for name, command in table.items():
            yield f'{prefix}{name}', command
            yield from walk(f'{prefix}{name} ', getattr(command, 'all_commands', {}))

    return dict(walk('', bot.all_commands)), {c.qualified_name: c for c in bot.tree.walk_commands()}


async def fail_to_reload(bot, ext, source):
    """The old version has to come back with the same commands. Returns the names of the text and slash commands."""
    ext('ext_a.py', source)
    await bot.load_extension('ext_a')
    before = group_tree(bot)
    ext('ext_a.py', source + '\nraise RuntimeError\n')
    for _ in range(2):  # a roll-back can itself be rolled back to
        assert await outcome(bot.reload_extension('ext_a')) == 'ExtensionFailed'
        assert group_tree(bot) == before
        assert list(bot.extensions) == ['ext_a']
    ext('ext_a.py', source)
    await bot.reload_extension('ext_a')
    after = group_tree(bot)
    for old, new in zip(before, after):
        assert not {id(command) for command in old.values()} & {id(command) for command in new.values()}
    return sorted(after[0]), sorted(after[1])


@pytest.mark.parametrize('source', [pytest.param(GROUPS, id='decorators'), pytest.param(FILLED_GROUPS, id='setup')])
async def test_roll_back_restores_groups(bot, ext, source):
    """The unload empties the groups of the module, and the roll-back runs setup, but not the decorators."""
    expected = (['admin', 'admin ban', 'mixed', 'mixed sub'], ['mixed', 'mixed sub'])
    assert await fail_to_reload(bot, ext, source) == expected


async def test_roll_back_restores_groups_in_groups_and_aliases(bot, ext):
    """Decorators and setup both add something to the same groups."""
    source = """
@commands.group(aliases=['a'])
async def admin(ctx): pass
@admin.command(aliases=['b', 'B2'])
async def ban(ctx): pass
@admin.group(aliases=['r'], case_insensitive=True)
async def role(ctx): pass
@role.command(aliases=['Plus'])
async def add(ctx): pass
@commands.command(aliases=['m'])
async def remove(ctx): pass
@commands.group()
async def extra(ctx): pass
@extra.command()
async def one(ctx): pass
@commands.command()
async def two(ctx): pass
async def setup(bot):
    role.add_command(remove)
    extra.add_command(two)
    admin.add_command(extra)
    bot.add_command(admin)
"""
    role = ['', ' add', ' m', ' plus', ' remove']
    inside = ['', ' B2', ' b', ' ban', ' extra', ' extra one', ' extra two']
    inside += [f' {name}{rest}' for name in ('r', 'role') for rest in role]
    text = sorted(group + rest for group in ('a', 'admin') for rest in inside)
    assert await fail_to_reload(bot, ext, source) == (text, [])


async def test_roll_back_restores_hybrid_groups(bot, ext):
    """The slash half also has a fallback, a subcommand without a text half, and one is text only."""
    source = """
import discord
@commands.hybrid_group(fallback='show')
async def mixed(ctx): pass
@mixed.command(aliases=['s'])
async def sub(ctx): pass
@mixed.command(with_app_command=False)
async def text(ctx): pass
@mixed.app_command.command()
async def slash(interaction: discord.Interaction): pass
@mixed.group()
async def nested(ctx): pass
@nested.command()
async def one(ctx): pass
@commands.hybrid_command()
async def two(ctx): pass
@commands.hybrid_command()
async def three(ctx): pass
async def setup(bot):
    nested.add_command(two)
    mixed.add_command(three)
    bot.add_command(mixed)
"""
    both = ['', ' nested', ' nested one', ' nested two', ' sub', ' three']
    assert await fail_to_reload(bot, ext, source) == (
        sorted(f'mixed{rest}' for rest in [*both, ' s', ' text']),
        sorted(f'mixed{rest}' for rest in [*both, ' show', ' slash']),
    )


async def test_roll_back_keeps_subcommands_that_setup_replaced(bot, ext):
    """setup uses the names of decorated subcommands for new objects."""
    source = """
@commands.group()
async def admin(ctx): pass
@admin.command(aliases=['b'])
async def ban(ctx): pass
@admin.command(aliases=['k'])
async def kick(ctx): pass
@admin.command()
async def mute(ctx): pass
async def setup(bot):
    gates.calls += 1
    admin.remove_command('ban')
    @admin.command(name='ban', aliases=['b'] if gates.calls == 1 else [], extras={'call': gates.calls})
    async def new(ctx): pass
    if gates.calls > 1:  # takes an alias of "kick"
        @admin.command(name='k', extras={'call': gates.calls})
        async def other(ctx): pass
    bot.add_command(admin)
"""
    ext('ext_a.py', source)
    await bot.load_extension('ext_a')
    before = bot.get_command('admin').all_commands.copy()
    ext('ext_a.py', 'raise RuntimeError')
    assert await outcome(bot.reload_extension('ext_a')) == 'ExtensionFailed'
    after = bot.get_command('admin').all_commands
    # "b" belonged to the first "ban", so it is gone with it
    assert (sorted(before), sorted(after)) == (['b', 'ban', 'k', 'kick', 'mute'], ['ban', 'k', 'kick', 'mute'])
    assert after['ban'].extras == after['k'].extras == {'call': 2}
    assert (after['kick'], after['mute']) == (before['kick'], before['mute'])


@pytest.mark.parametrize('reloads', [0, 1, 2])
@pytest.mark.parametrize('kind', ['', 'hybrid_'])
@pytest.mark.parametrize('changes', [{'aliases': ['new']}, {'name': 'new'}, {'name': 'new', 'aliases': []}], ids=str)
@pytest.mark.parametrize('remove', ['item', 'child'])
async def test_removal_from_a_group_after_a_roll_back_and_an_update(bot, ext, reloads, kind, changes, remove):
    """A failed reload changes nothing: an updated command is removed with all names that it was added with."""
    source = f"""
@commands.{kind}group()
async def outer(ctx): pass
@outer.group()
async def inner(ctx): pass
@outer.command(aliases=['a', 'b'])
async def item(ctx): pass
@inner.command(aliases=['c'])
async def child(ctx): pass
async def setup(bot): bot.add_command(outer)
"""
    ext('ext_a.py', source)
    await bot.load_extension('ext_a')
    ext('ext_a.py', 'raise RuntimeError')
    for _ in range(reloads):
        assert await outcome(bot.reload_extension('ext_a')) == 'ExtensionFailed'
    outer = bot.get_command('outer')
    inner = outer.get_command('inner')
    outer.get_command('item').update(**changes)
    inner.get_command('child').update(**changes)
    assert (sorted(outer.all_commands), sorted(inner.all_commands)) == (['a', 'b', 'inner', 'item'], ['c', 'child'])
    if remove == 'item':
        outer.remove_command('item')
        left = ['inner'], ['c', 'child']
    else:
        inner.remove_command('child')
        left = ['a', 'b', 'inner', 'item'], []
    assert (sorted(outer.all_commands), sorted(inner.all_commands)) == left
    if kind:
        # Each text command has one slash command, whatever its aliases are
        slash = [sorted(set(names) - {'a', 'b', 'c'}) for names in left]
        assert [sorted(group.app_command._children) for group in (outer, inner)] == slash


@pytest.mark.parametrize('kind', ['', 'hybrid_'])
@pytest.mark.parametrize('how', ['decorator', 'setup'])
@pytest.mark.parametrize('changes', [{'name': 'new'}, {'name': 'new', 'aliases': ['x']}, {'aliases': ['x']}], ids=str)
async def test_failed_reload_after_an_update_of_subcommands(bot, ext, kind, how, changes):
    """An unload empties a group also if a command in it was renamed. Otherwise setup can't fill it again."""
    source = f"""
@commands.{kind}group()
async def outer(ctx): pass
@outer.group()
async def inner(ctx): pass
{'@outer.command' if how == 'decorator' else f'@commands.{kind}command'}(aliases=['a'])
async def item(ctx): pass
{'@inner.command' if how == 'decorator' else f'@commands.{kind}command'}(aliases=['b'])
async def child(ctx): pass
async def setup(bot):
    if {how == 'setup'}:
        outer.add_command(item)
        inner.add_command(child)
    bot.add_command(outer)
"""
    ext('ext_a.py', source)
    await bot.load_extension('ext_a')
    outer = bot.get_command('outer')
    inner = outer.get_command('inner')
    item, child = outer.get_command('item'), inner.get_command('child')
    item.update(**changes)
    child.update(**changes)
    ext('ext_a.py', 'raise RuntimeError')
    for _ in range(2):
        assert await outcome(bot.reload_extension('ext_a')) == 'ExtensionFailed'
        assert (bot.get_command('outer'), list(bot.extensions)) == (outer, ['ext_a'])
        assert {outer.get_command(name) for name in outer.all_commands} == {inner, item}
        assert set(inner.all_commands.values()) == {child}
    await bot.unload_extension('ext_a')
    assert (outer.all_commands, inner.all_commands, registered(bot, 'ext_a')) == ({}, {}, {})


@pytest.mark.parametrize('end', ['unload', 'failed reload'])
async def test_emptying_a_hybrid_group_keeps_a_slash_command_with_the_name_of_an_alias(bot, ext, end):
    """The fallback exists only as a slash command, so nobody else has to remove or add it."""
    ext(
        'ext_a.py',
        """
        calls = []
        class Outer(commands.HybridGroup):
            def remove_command(self, name):
                calls.append(name)
                return super().remove_command(name)
        async def outer(ctx): pass
        outer = Outer(outer, fallback='show')
        @outer.command(aliases=['show'])
        async def item(ctx): pass
        async def setup(bot): bot.add_command(outer)
        """,
    )
    await bot.load_extension('ext_a')
    outer = bot.get_command('outer')
    slash, calls = outer.app_command, sys.modules['ext_a'].calls
    assert {command.name for command in slash.commands} == {'item', 'show'}
    if end == 'unload':
        await bot.unload_extension('ext_a')
        assert [command.name for command in slash.commands] == ['show'] and outer.all_commands == {}
    else:
        ext('ext_a.py', 'raise RuntimeError')
        assert await outcome(bot.reload_extension('ext_a')) == 'ExtensionFailed'
        assert {command.name for command in outer.app_command.commands} == {'item', 'show'}
        assert sorted(outer.all_commands) == ['item', 'show']
    assert calls == ['item']


async def test_roll_back_restores_groups_that_setup_updates(bot, ext, gates):
    """Command.update can give a group new dictionaries for its subcommands."""
    source = GROUPS.replace(
        'async def setup(bot):',
        """async def setup(bot):
    gates.calls += 1
    if gates.calls > 1:
        admin.update(help='new')
        mixed.update(help='new')""",
    )
    ext('ext_a.py', source)
    await bot.load_extension('ext_a')
    before = names(bot)
    ext('ext_a.py', 'raise RuntimeError')
    assert await outcome(bot.reload_extension('ext_a')) == 'ExtensionFailed'
    assert names(bot) == before == (['admin', 'admin ban', 'mixed', 'mixed sub'], ['mixed', 'mixed sub'])


@pytest.mark.parametrize('first', [1, 2], ids=['always', 'in the roll-back'])
@pytest.mark.parametrize('update', ["nested.update(help='new')", "nested.update(name='other')", 'one.update()'])
async def test_roll_back_restores_nested_groups_that_setup_updates(bot, ext, gates, update, first):
    """An update leaves the slash halves that the group around it has in place. A first load does the same."""
    source = f"""
@commands.hybrid_group()
async def mixed(ctx): pass
@mixed.group()
async def nested(ctx): pass
@nested.command()
async def one(ctx): pass
async def setup(bot):
    gates.calls += 1
    if gates.calls >= {first}: {update}
    bot.add_command(mixed)
"""
    ext('ext_a.py', source)
    await bot.load_extension('ext_a')
    before = bot.tree.get_command('mixed').get_command('nested').get_command('one')
    text, slash = names(bot)
    ext('ext_a.py', 'raise RuntimeError')
    assert await outcome(bot.reload_extension('ext_a')) == 'ExtensionFailed'
    if update != "nested.update(name='other')":
        assert names(bot)[0] == text
    # what an interaction with "/mixed nested one" looks for
    assert bot.tree.get_command('mixed').get_command('nested').get_command('one') is before
    assert names(bot)[1] == slash


async def test_roll_back_restores_the_subcommand_of_another_extension(bot, ext):
    ext('ext_a.py', GROUPS)
    ext(
        'ext_b.py',
        """
        @commands.command()
        async def extra(ctx): pass
        async def setup(bot): bot.get_command('admin').add_command(extra)
        """,
    )
    await bot.load_extension('ext_a')
    await bot.load_extension('ext_b')
    before = group_tree(bot)
    assert 'admin extra' in before[0]
    ext('ext_a.py', 'raise RuntimeError')
    assert await outcome(bot.reload_extension('ext_a')) == 'ExtensionFailed'
    assert group_tree(bot) == before


async def test_roll_back_that_can_not_restore_a_group_leaves_nothing(bot, ext, gates):
    source = """
class Table(dict):
    def __setitem__(self, name, command):
        if gates.fail: raise RuntimeError('full')
        super().__setitem__(name, command)
@commands.group()
async def admin(ctx): pass
admin.all_commands = Table()
@admin.command()
async def ban(ctx): pass
async def setup(bot): bot.add_command(admin)
"""
    ext('ext_a.py', source)
    await bot.load_extension('ext_a')
    gates.fail.add('restore')
    ext('ext_a.py', "raise ValueError('new')")
    with pytest.raises(RuntimeError, match='full') as info:
        await bot.reload_extension('ext_a')
    assert str(info.value.__context__.original) == 'new'
    assert registered(bot, 'ext_a') == {}


@pytest.mark.parametrize('once', [True, False])
@pytest.mark.parametrize('when', ['before', 'after'])
@pytest.mark.parametrize('what', ['remove_cog', 'remove_command'])
@pytest.mark.parametrize('operation', ['unload', 'reload', 'load'])
async def test_overrides_that_fail_do_not_stop_an_unload(ext, gates, operation, what, when, once):
    """The error comes before or after the override has called the original. Nothing may stay, or everything has to come back."""

    def fail(place):
        if place in gates.fail:
            if once:
                gates.fail.clear()
            raise RuntimeError(place)

    class Bot(commands.Bot):
        async def remove_cog(self, name, /, **kwargs):
            fail('remove_cog before')
            await super().remove_cog(name, **kwargs)
            fail('remove_cog after')

        def remove_command(self, name, /):
            fail('remove_command before')
            super().remove_command(name)
            fail('remove_command after')

    bot = make_bot(Bot)
    source = (
        GROUPS
        + """
class One(commands.Cog):
    def bot_check(self, ctx): return True
    @commands.Cog.listener()
    async def on_one(self): pass
    @commands.command()
    async def one(self, ctx): pass
    @commands.hybrid_command()
    async def both(self, ctx): pass
class Two(commands.Cog): pass
_setup = setup
async def setup(bot):
    await _setup(bot)
    await bot.add_cog(One())
    await bot.add_cog(Two())
    if 'setup' in gates.fail: raise ValueError
async def teardown(bot): gates.log.append('teardown')
"""
    )
    ext('ext_a.py', source)
    if operation == 'load':
        gates.fail.update({'setup', f'{what} {when}'})
        assert await outcome(bot.load_extension('ext_a')) == 'ExtensionFailed'
    else:
        await bot.load_extension('ext_a')
        before = registered(bot, 'ext_a')
        groups = group_tree(bot)[0]
        gates.fail.add(f'{what} {when}')
        with pytest.raises(RuntimeError, match=f'{what} {when}'):
            await getattr(bot, f'{operation}_extension')('ext_a')
    assert registered(bot, 'ext_a') == (before if operation == 'reload' else {})
    if operation == 'reload':
        after = group_tree(bot)[0]
        assert (sorted(after), after['mixed sub']) == (sorted(groups), groups['mixed sub'])
    assert gates.log == ['teardown']


async def test_group_that_can_not_be_emptied_does_not_stop_an_unload(bot, ext, gates):
    source = """
class Refuses(commands.Group):
    def remove_command(self, name, /): raise RuntimeError(name)
@commands.group(cls=Refuses)
async def admin(ctx): pass
@admin.command()
async def ban(ctx): pass
async def on_x(): pass
async def setup(bot):
    bot.add_command(admin)
    bot.add_listener(on_x)
async def teardown(bot): gates.log.append('teardown')
"""
    ext('ext_a.py', source)
    await bot.load_extension('ext_a')
    with pytest.raises(RuntimeError, match='ban'):
        await bot.unload_extension('ext_a')
    assert (registered(bot, 'ext_a'), gates.log) == ({}, ['teardown'])


def contexts(error):
    """The error, what was being handled when it was raised, and so on."""
    found = []
    while error is not None:
        found.append(str(error))
        error = error.__context__
    return found


@pytest.mark.parametrize('what', ['remove_cog', 'remove_command'])
async def test_errors_of_overrides_keep_their_context(ext, gates, what):
    def fail(place):
        if place == what:
            try:
                raise RuntimeError('database')
            except RuntimeError:
                raise RuntimeError(place)

    class Bot(commands.Bot):
        async def remove_cog(self, name, /, **kwargs):
            fail('remove_cog')

        def remove_command(self, name, /):
            fail('remove_command')

    bot = make_bot(Bot)
    ext(
        'ext_a.py',
        GROUPS.replace('bot):', "bot):\n    await bot.add_cog(type('One', (commands.Cog,), {'__module__': __name__})())"),
    )
    await bot.load_extension('ext_a')
    with pytest.raises(RuntimeError) as info:
        try:
            raise RuntimeError('caller')
        except RuntimeError:
            await bot.unload_extension('ext_a')
    assert contexts(info.value) == [what, 'database', 'caller']


async def test_override_of_remove_cog_that_is_cancelled(ext, gates):
    class Bot(commands.Bot):
        async def remove_cog(self, name, /, **kwargs):
            await gates.wait(name)
            await super().remove_cog(name, **kwargs)

    bot = make_bot(Bot)
    ext('ext_a.py', TWO_COGS.format(version=1))
    await bot.load_extension('ext_a')
    task = await gates.start(bot.unload_extension('ext_a'))
    task.cancel()
    await gates.until('Two')
    gates.release('Two')
    await asyncio.wait([task], timeout=5)
    assert task.cancelled()
    assert registered(bot, 'ext_a') == {}


@pytest.mark.parametrize('how', ['cancelled', 'fails'])
async def test_reload_whose_cog_unload_does_not_end_well(bot, ext, gates, how):
    """An error brings everything back, also the groups. A cancellation brings nothing back."""
    ext(
        'ext_a.py',
        GROUPS
        + """
class One(commands.Cog):
    async def cog_unload(self): await gates.wait('unload')
    async def cog_load(self): gates.log.append('load')
_setup = setup
async def setup(bot):
    await _setup(bot)
    await bot.add_cog(One())
""",
    )
    remove_cog = bot.remove_cog

    async def failing(name, **kwargs):
        await remove_cog(name, **kwargs)
        raise RuntimeError

    if how == 'fails':
        bot.remove_cog = failing
    await bot.load_extension('ext_a')
    before = group_tree(bot)
    task = await gates.start(bot.reload_extension('ext_a'))
    if how == 'fails':
        gates.release('unload')
        assert await outcome(task) == 'RuntimeError'
        assert (group_tree(bot), gates.log) == (before, ['load', 'unload', 'load'])
    else:
        await cancel(task)
        assert (registered(bot, 'ext_a'), gates.log) == ({}, ['load', 'unload'])


@pytest.mark.parametrize('how', ['reload', 'unload'])
async def test_group_that_outlives_its_module(bot, ext, gates, how):
    """An unload empties the groups, so that setup of the next version can fill the same object again."""
    ext(
        'ext_a.py',
        """
        @commands.group()
        async def admin(ctx): pass
        @commands.command()
        async def ban(ctx): pass
        async def setup(bot):
            gates.group = getattr(gates, 'group', admin)
            gates.group.add_command(ban)
            bot.add_command(gates.group)
        """,
    )
    await bot.load_extension('ext_a')
    if how == 'reload':
        await bot.reload_extension('ext_a')
    else:
        await bot.unload_extension('ext_a')
        await bot.load_extension('ext_a')
    assert names(bot) == (['admin', 'admin ban'], [])


# ---- modules


async def test_failed_import_drops_the_submodules(bot, ext):
    """The next load has to read files that were corrected meanwhile."""
    ext('ext_p/__init__.py', 'from . import good, bad\nVALUE = good.VALUE\nasync def setup(bot): pass\n')
    ext('ext_p/good.py', 'VALUE = 1\n')
    ext('ext_p/bad.py', 'raise RuntimeError\n')
    assert await outcome(bot.load_extension('ext_p')) == 'ExtensionFailed'
    assert registered(bot, 'ext_p') == {}
    ext('ext_p/good.py', 'VALUE = 2\n')
    ext('ext_p/bad.py', '')
    await bot.load_extension('ext_p')
    assert bot.extensions['ext_p'].VALUE == 2


@pytest.mark.parametrize('failure', ['raise RuntimeError', '', 'async def setup(bot): raise RuntimeError'])
async def test_failed_load_keeps_what_was_imported_before(bot, ext, failure):
    ext('ext_p/__init__.py', '')
    ext('ext_p/tool.py', '')
    tool = importlib.import_module('ext_p.tool')
    package = sys.modules['ext_p']
    ext('ext_p/__init__.py', failure)
    assert await outcome(bot.load_extension('ext_p')) in ('ExtensionFailed', 'NoEntryPointError')
    assert (sys.modules.get('ext_p'), sys.modules.get('ext_p.tool')) == (package, tool)


@pytest.mark.parametrize('failure', ['import', 'no setup', 'setup', 'teardown', 'cancelled'])
async def test_failed_load_leaves_no_submodules_in_packages_that_stay(bot, ext, gates, failure):
    """The import system makes a submodule an attribute of its package, where the next import would find it."""
    ext('ext_p/__init__.py', '')
    ext('ext_p/parts/__init__.py', 'def remember(x):\n    global value\n    value = x\n')
    ext('ext_p/parts/tool.py', '')
    ext('ext_p/parts/good.py', 'VALUE = 1\nfrom . import remember\nremember(commands)\n')
    ext('ext_p/parts/bad.py', 'raise RuntimeError\n')
    tool = importlib.import_module('ext_p.parts.tool')
    parts = sys.modules['ext_p.parts']
    sys.modules['ext_p.parts.blocked'] = None  # Python allows this, to make an import fail
    source = {
        'import': 'from .parts import good, bad\n',
        'no setup': 'from .parts import good\n',
        'setup': 'from .parts import good\nasync def setup(bot): raise RuntimeError\n',
        'teardown': """
            async def setup(bot): raise RuntimeError
            async def teardown(bot): from .parts import good
            """,
        'cancelled': 'from .parts import good\nasync def setup(bot): await gates.wait("setup")\n',
    }[failure]
    ext('ext_p/__init__.py', source)
    task = await gates.start(bot.load_extension('ext_p'))
    if failure == 'cancelled':
        await cancel(task)
    else:
        assert await outcome(task) in ('ExtensionFailed', 'NoEntryPointError')
    assert sys.modules['ext_p.parts'] is parts
    assert (sys.modules['ext_p.parts.tool'], parts.tool, parts.value) == (tool, tool, commands)
    ext('ext_p/parts/good.py', 'VALUE = 2\n')
    ext('ext_p/__init__.py', 'from .parts import good\nasync def setup(bot): pass\n')
    await bot.load_extension('ext_p')
    assert bot.extensions['ext_p'].good.VALUE == 2


async def test_failed_load_keeps_the_attribute_of_a_module_that_stays(bot, ext):
    """ext_p.parts gets its attribute "child" back during the load. That module was imported before, so both stay."""
    ext('ext_p/__init__.py', '')
    ext('ext_p/parts/__init__.py', '')
    ext('ext_p/parts/child.py', '')
    child = importlib.import_module('ext_p.parts.child')
    parts = sys.modules['ext_p.parts']
    del parts.child
    ext('ext_p/__init__.py', 'from . import parts\nfrom .parts import child\nparts.child = child\nraise RuntimeError\n')
    assert await outcome(bot.load_extension('ext_p')) == 'ExtensionFailed'
    assert sys.modules['ext_p.parts.child'] is child
    assert getattr(parts, 'child', None) is child


async def test_reload_reads_submodules_again(bot, ext):
    ext('ext_p/__init__.py', 'async def setup(bot):\n    from .cog import C\n    await bot.add_cog(C())\n')
    ext('ext_p/cog.py', 'class C(commands.Cog):\n    version = 1\n')
    await bot.load_extension('ext_p')
    ext('ext_p/cog.py', 'class C(commands.Cog):\n    version = 2\n')
    await bot.reload_extension('ext_p')
    assert bot.cogs['C'].version == 2
    await bot.unload_extension('ext_p')
    assert registered(bot, 'ext_p') == {}


async def test_extension_in_an_extension_stays_complete(bot, ext):
    """ext_p is reloaded and unloaded while ext_p.child is loaded as an extension of its own."""
    ext('ext_p/__init__.py', 'from . import tool\nVALUE = tool.VALUE\nasync def setup(bot): pass\n')
    ext('ext_p/tool.py', 'VALUE = 1\n')
    ext(
        'ext_p/child/__init__.py',
        """
        from . import part
        @commands.hybrid_command()
        async def hybrid(ctx): pass
        async def on_x(): pass
        class Child(commands.Cog): pass
        async def setup(bot):
            bot.add_command(hybrid)
            bot.add_listener(on_x)
            await bot.add_cog(Child())
        """,
    )
    ext('ext_p/child/part.py', '')
    await bot.load_extension('ext_p')
    await bot.load_extension('ext_p.child')
    child, part = sys.modules['ext_p.child'], sys.modules['ext_p.child.part']
    before = registered(bot, 'ext_p')
    ext('ext_p/tool.py', 'VALUE = 2\n')
    await bot.reload_extension('ext_p')
    assert bot.extensions['ext_p'].VALUE == 2
    assert registered(bot, 'ext_p') == before
    await bot.unload_extension('ext_p')
    modules = ['ext_p.child', 'ext_p.child.part']
    assert registered(bot, 'ext_p') == {**before, 'extensions': ['ext_p.child'], 'modules': modules}
    assert (sys.modules['ext_p.child'], sys.modules['ext_p.child.part']) == (child, part)
    await bot.unload_extension('ext_p.child')
    assert registered(bot, 'ext_p') == {}


@pytest.mark.parametrize('broken', [False, True])
async def test_roll_back_reads_an_extension_in_the_extension_again(bot, ext, broken):
    """The old setup of ext_p loads ext_p.child from its present files. None of them may come from the old version."""
    ext(
        'ext_p/__init__.py',
        """
        async def setup(bot): await bot.load_extension('ext_p.child')
        async def teardown(bot): await bot.unload_extension('ext_p.child')
        """,
    )
    ext('ext_p/child/__init__.py', 'from .part import OLD as VALUE\nasync def setup(bot): pass\n')
    ext('ext_p/child/part.py', 'OLD = 1\n')
    await bot.load_extension('ext_p')
    parent = bot.extensions['ext_p']
    ext('ext_p/__init__.py', 'raise RuntimeError')
    ext('ext_p/child/__init__.py', 'from .part import NEW as VALUE\nasync def setup(bot): pass\n')
    ext('ext_p/child/part.py', 'raise RuntimeError' if broken else 'NEW = 2\n')
    with pytest.raises(commands.ExtensionFailed) as info:
        await bot.reload_extension('ext_p')
    if broken:
        assert info.value.name == 'ext_p.child'
        assert registered(bot, 'ext_p') == {}
    else:
        assert info.value.name == 'ext_p'
        assert (bot.extensions['ext_p'], bot.extensions['ext_p.child'].VALUE) == (parent, 2)


async def test_failed_load_keeps_an_extension_that_setup_has_loaded(bot, ext):
    """ext_p.parts was imported before, so it stays. Its attribute "child" is not the module that became the extension."""
    ext('ext_p/__init__.py', '')
    ext('ext_p/parts/__init__.py', '')
    ext('ext_p/parts/child.py', EMPTY)
    parts = importlib.import_module('ext_p.parts')
    source = """
        from .parts import child
        async def setup(bot):
            await bot.load_extension('ext_p.parts.child')
            raise RuntimeError
        """
    ext('ext_p/__init__.py', source)
    assert await outcome(bot.load_extension('ext_p')) == 'ExtensionFailed'
    assert sys.modules['ext_p.parts'] is parts
    from ext_p.parts import child  # type: ignore

    assert child is bot.extensions['ext_p.parts.child'] is sys.modules['ext_p.parts.child']


async def test_failed_load_keeps_the_extension_and_not_its_module_from_before(bot, ext):
    """ext_p.child was imported before. Then setup of ext_p loads it as an extension, and fails."""
    ext('ext_p/__init__.py', '')
    ext('ext_p/child.py', EMPTY)
    importlib.import_module('ext_p.child')
    ext('ext_p/__init__.py', "async def setup(bot):\n    await bot.load_extension('ext_p.child')\n    raise RuntimeError\n")
    assert await outcome(bot.load_extension('ext_p')) == 'ExtensionFailed'
    assert sys.modules['ext_p.child'] is bot.extensions['ext_p.child']


async def test_extension_in_an_extension_that_is_being_loaded(bot, ext, gates):
    """ext_p is unloaded while ext_p.child is in setup and not listed yet."""
    gates.hold = {'load'}
    ext('ext_p/__init__.py', EMPTY)
    ext('ext_p/child.py', TWO_COGS.format(version=1))
    await bot.load_extension('ext_p')
    task = await gates.start(bot.load_extension('ext_p.child'))
    gates.release('one.load')
    await gates.until('two.load')
    await bot.unload_extension('ext_p')
    gates.release('two.load')
    await finish(task)
    assert sorted(bot.cogs) == ['One', 'Two']
    assert sys.modules['ext_p.child'] is bot.extensions['ext_p.child']


async def test_module_that_two_extensions_use_belongs_to_the_inner_one(bot, ext):
    """ext_p adds a cog from ext_p.part, which is an extension too."""
    ext('ext_p/__init__.py', 'from .part import Shared\nasync def setup(bot): await bot.add_cog(Shared())\n')
    ext('ext_p/part.py', 'class Shared(commands.Cog): pass\n' + EMPTY)
    await bot.load_extension('ext_p')
    await bot.load_extension('ext_p.part')
    await bot.unload_extension('ext_p')
    assert list(bot.cogs) == ['Shared']
    await bot.unload_extension('ext_p.part')
    assert registered(bot, 'ext_p') == {}


async def test_unload_keeps_a_cog_that_another_extension_replaced_meanwhile(bot, ext, gates):
    gates.hold = {'unload'}
    ext('ext_a.py', TWO_COGS.format(version=1))
    ext(
        'ext_b.py',
        """
        class Two(commands.Cog): pass
        async def setup(bot): await bot.add_cog(Two(), override=True)
        """,
    )
    await bot.load_extension('ext_a')
    task = await gates.start(bot.unload_extension('ext_a'))
    await bot.load_extension('ext_b')
    gates.release('one.unload')
    await finish(task)
    assert (list(bot.extensions), list(bot.cogs)) == (['ext_b'], ['Two'])
    assert bot.cogs['Two'].__module__ == 'ext_b'


async def test_reload_fails_if_another_extension_replaced_a_cog_meanwhile(bot, ext, gates):
    """Neither version of ext_a can add "Two" again, so ext_a is unloaded. ext_b stays complete."""
    gates.hold = {'unload'}
    ext('ext_a.py', TWO_COGS.format(version=1))
    ext(
        'ext_b.py',
        """
        class Two(commands.Cog): pass
        async def setup(bot): await bot.add_cog(Two(), override=True)
        """,
    )
    await bot.load_extension('ext_a')
    task = await gates.start(bot.reload_extension('ext_a'))
    await bot.load_extension('ext_b')
    gates.release('one.unload')
    assert await outcome(task) == 'ClientException'
    assert registered(bot, 'ext_a') == {'cogs': ['Two'], 'extensions': ['ext_b']}
    assert bot.cogs['Two'].__module__ == 'ext_b'


# ---- memory


@pytest.mark.parametrize('source', [pytest.param(GROUPS, id='decorators'), pytest.param(FILLED_GROUPS, id='setup')])
async def test_groups_are_collected_after_an_unload(bot, ext, source):
    ext('ext_a.py', source)
    await bot.load_extension('ext_a')
    refs = [weakref.ref(bot.get_command(name)) for name in ('admin', 'admin ban', 'mixed', 'mixed sub')]
    refs.append(weakref.ref(bot.extensions['ext_a']))
    await bot.unload_extension('ext_a')
    gc.collect()
    assert registered(bot, 'ext_a') == {}
    assert [ref() for ref in refs] == [None] * 5


@pytest.mark.parametrize('how', ['unload', 'fail', 'cancel'])
async def test_modules_and_cogs_are_collected(ext, gates, how):
    refs = []

    class Bot(commands.Bot):
        async def add_cog(self, cog, /, **kwargs):
            refs.extend((weakref.ref(cog), weakref.ref(sys.modules[cog.__module__])))
            await super().add_cog(cog, **kwargs)

    bot = make_bot(Bot)
    ext('ext_a.py', TWO_COGS.format(version=1))
    if how == 'unload':
        await bot.load_extension('ext_a')
        await bot.reload_extension('ext_a')
        await bot.unload_extension('ext_a')
    elif how == 'fail':

        @bot.command()
        async def two(ctx): ...

        assert await outcome(bot.load_extension('ext_a')) == 'ExtensionFailed'
    else:
        gates.hold = {'load'}
        task = await gates.start(bot.load_extension('ext_a'))
        await cancel(task)
        del task
    gc.collect()
    assert refs and [ref() for ref in refs] == [None] * len(refs)


# ---- cooldowns and limits after a failed reload

LIMITS = """
from discord import app_commands
async def body(ctx):
    gates.log.append(ctx.author.id)
    await gates.wait(f'use {ctx.author.id}')
class Jobs(commands.Cog):
    @commands.hybrid_command()
    @commands.max_concurrency(1, wait=True)
    async def one(self, ctx): await body(ctx)
    @commands.hybrid_command()
    @commands.cooldown(1, 60, commands.BucketType.user)
    async def often(self, ctx): gates.log.append(ctx.author.id)
    @commands.hybrid_group(fallback='show')
    async def group(self, ctx): pass
    @group.command()
    @commands.max_concurrency(1, wait=True)
    async def child(self, ctx): await body(ctx)
    @app_commands.command()
    @app_commands.checks.cooldown(1, 60)
    async def slash(self, interaction): gates.log.append(interaction.user.id)
class Later(commands.Cog):
    async def cog_load(self):
        if 'later' in gates.hold: await gates.wait('later')
async def setup(bot):
    await bot.add_cog(Jobs())
    await bot.add_cog(Later())
"""


@contextlib.asynccontextmanager
async def limited(ext, source=LIMITS):
    """A bot with the extension, which gets messages and interactions."""
    world = World()
    app = Application(commands.Bot(**BOT), 900, world)
    app.errors = errors = []

    async def on_command_error(ctx, error):
        errors.append(type(error).__name__)

    async def on_error(interaction, error):
        errors.append(type(error).__name__)

    app.bot.on_command_error = on_command_error
    app.bot.tree.on_error = on_error
    with wall(world.local):
        async with app.connected(memory=True):
            ext('ext_a.py', source)
            await app.bot.load_extension('ext_a')
            app.register()
            yield app


async def reload_that_fails(app, ext, source='raise RuntimeError'):
    before = app.bot.get_cog('Jobs')
    ext('ext_a.py', source)
    assert await outcome(app.bot.reload_extension('ext_a')) == 'ExtensionFailed'
    after = app.bot.get_cog('Jobs')
    assert after is not before and type(after) is type(before)


@pytest.mark.parametrize('kind', ['text', 'slash'])
@pytest.mark.parametrize('name', ['one', 'group child'])
async def test_failed_reload_keeps_the_limit_of_running_uses(ext, gates, name, kind):
    """One use runs and one waits. A third one has to wait for both, although it gets a new cog."""
    async with limited(ext) as app:
        for user in (1, 2):
            app.invoke(kind, name, user)
            await settle()
        for _ in range(2):  # the second roll-back goes on with what the first one took over
            await reload_that_fails(app, ext)
        app.invoke(kind, name, 3)
        await settle()
        for user in (1, 2, 3):
            assert gates.log[-1] == f'use {user}'
            gates.release(f'use {user}')
            await settle()
        command = app.bot.get_command(name)
        assert command._max_concurrency._mapping == {}
        assert app.errors == []


@pytest.mark.parametrize(('kind', 'name'), [('text', 'often'), ('slash', 'often'), ('slash', 'slash')])
async def test_failed_reload_keeps_cooldowns(ext, gates, kind, name):
    async with limited(ext) as app:
        app.invoke(kind, name, 1)
        await settle()
        await reload_that_fails(app, ext)
        app.invoke(kind, name, 1, at=30)
        app.invoke(kind, name, 2, at=31)
        await settle()
        assert (gates.log, app.errors) == ([1, 2], ['CommandOnCooldown'])
        app.invoke(kind, name, 1, at=61)
        await settle()
        assert gates.log == [1, 2, 1]


async def test_limits_hold_while_a_roll_back_goes_on(ext, gates):
    """The old setup adds the first cog, and waits in the second one. People can use the first one already."""
    async with limited(ext) as app:
        app.invoke('text', 'one', 1)
        await settle()
        ext('ext_a.py', 'raise RuntimeError')
        gates.hold = {'later'}
        reload = await gates.start(app.bot.reload_extension('ext_a'))
        app.invoke('text', 'one', 2)
        await settle()
        assert gates.log == [1, 'use 1', 'later']
        gates.release('later')
        gates.release('use 1')
        assert await outcome(reload) == 'ExtensionFailed'
        await settle()
        assert gates.log[-1] == 'use 2'
        gates.release('use 2')


async def test_failed_reload_keeps_the_limits_of_two_cogs_of_one_class_apart(ext, gates):
    source = """
    class Shop(commands.Cog):
        def __init__(self, name):
            self.__cog_name__ = name
            self.buy.update(name=name)
        @commands.command()
        @commands.max_concurrency(1, wait=False)
        async def buy(self, ctx):
            gates.log.append(self.qualified_name)
            await gates.wait(f'use {ctx.author.id}')
    async def setup(bot):
        await bot.add_cog(Shop('east'))
        await bot.add_cog(Shop('west'))
    """
    async with limited(ext, source) as app:
        app.invoke('text', 'east', 1)
        await settle()
        ext('ext_a.py', 'raise RuntimeError')
        assert await outcome(app.bot.reload_extension('ext_a')) == 'ExtensionFailed'
        app.invoke('text', 'east', 2)
        await settle()
        assert app.errors == ['MaxConcurrencyReached']
        app.invoke('text', 'west', 3)
        await settle()
        assert (gates.log, len(app.errors)) == (['east', 'use 1', 'west', 'use 3'], 1)
        for user in (1, 3):
            gates.release(f'use {user}')


CHANGING = """
settings = set()
class Jobs(commands.Cog):
    def __init__(self):
        self.__cog_commands__ = tuple(c for c in self.__cog_commands__ if c.name not in settings)
    @commands.command()
    @commands.cooldown(1, 600)
    async def first(self, ctx): pass
    @commands.command()
    @commands.max_concurrency(1, wait=False)
    async def second(self, ctx): pass
    @commands.command()
    async def third(self, ctx): pass
    async def same(self, ctx): pass
    fourth = commands.command(name='fourth')(commands.cooldown(1, 600)(same))
    del same.__commands_cooldown__
    fifth = commands.command(name='fifth')(commands.max_concurrency(2)(same))
    del same.__commands_max_concurrency__
async def setup(bot):
    await bot.add_cog(Jobs())
"""


@pytest.mark.parametrize('left_out', [None, 'first', 'second', 'third', 'fourth', 'fifth'])
async def test_failed_reload_gives_no_command_the_limits_of_another(bot, ext, left_out):
    """A setting that changed while the bot ran lets __init__ leave out a command. Two others share a function."""
    ext('ext_a.py', CHANGING)
    await bot.load_extension('ext_a')
    old = {command.name: command for command in bot.get_cog('Jobs').get_commands()}
    assert old['fourth'].callback is old['fifth'].callback
    assert (old['fourth']._buckets.valid, old['fifth']._buckets.valid) == (True, False)
    old['third'].update(name='renamed')
    sys.modules['ext_a'].settings.add(left_out)
    ext('ext_a.py', 'raise RuntimeError')
    assert await outcome(bot.reload_extension('ext_a')) == 'ExtensionFailed'
    new = {command.name: command for command in bot.get_cog('Jobs').get_commands()}
    assert new.keys() == {'first', 'second', 'third', 'fourth', 'fifth'} - {left_out}
    for name, command in new.items():
        before = old[name]
        if left_out in ('fourth', 'fifth') and name in ('fourth', 'fifth'):  # nothing tells which of them is left
            assert command._buckets is not before._buckets
            assert (command._buckets.valid, command._max_concurrency is None) == (name == 'fourth', name == 'fourth')
        else:
            assert command._buckets is before._buckets
            assert command._max_concurrency is before._max_concurrency


@pytest.mark.parametrize('end', ['both go back', 'the first is cancelled', 'the first fails'])
async def test_two_roll_backs_at_once_keep_their_limits(bot, ext, gates, end):
    """Each keeps the limits of its own cogs until it is done, and no longer."""
    source = """
    class {0}(commands.Cog):
        @commands.command(name='{0}')
        @commands.max_concurrency(1)
        async def run(self, ctx): pass
    async def setup(bot):
        if '{0}' in gates.hold: await gates.wait('{0}')
        if '{0}' in gates.fail: raise RuntimeError
        await bot.add_cog({0}())
    """
    for file, name in (('ext_a', 'A'), ('ext_b', 'B')):
        ext(f'{file}.py', source.format(name))
        await bot.load_extension(file)
    limits = {name: bot.get_cog(name).run._max_concurrency for name in 'AB'}
    classes = [type(bot.get_cog(name)) for name in 'AB']
    for file in ('ext_a', 'ext_b'):
        ext(f'{file}.py', 'raise RuntimeError')
    gates.hold = {'A', 'B'}
    first = await gates.start(bot.reload_extension('ext_a'))
    second = await gates.start(bot.reload_extension('ext_b'))
    if end == 'the first is cancelled':
        await cancel(first)
    else:
        gates.fail = {'A'} if end == 'the first fails' else set()
        gates.release('A')
        assert await outcome(first) == ('RuntimeError' if gates.fail else 'ExtensionFailed')
    gates.hold, gates.fail = set(), set()
    gates.release('B')
    assert await outcome(second) == 'ExtensionFailed'
    assert bot.get_cog('B').run._max_concurrency is limits['B']
    if end == 'both go back':
        assert bot.get_cog('A').run._max_concurrency is limits['A']
    else:
        assert bot.get_cog('A') is None

    for cls in classes:
        await bot.remove_cog(cls.__name__)
        await bot.add_cog(cls())
        assert bot.get_cog(cls.__name__).run._max_concurrency is not limits[cls.__name__]


@pytest.mark.parametrize(('which', 'shared'), [('same class', True), ('same name', False), ('no extension', False)])
async def test_cog_that_something_else_adds_during_a_roll_back(bot, ext, gates, which, shared):
    """It can have the old limits only if it could be the cog that comes back."""
    source = """
    class {0}(commands.Cog):
        @commands.command(name='{0}')
        @commands.max_concurrency(1)
        async def run(self, ctx): pass
    async def setup(bot):
        if gates.hold: await gates.wait('setup')
        await bot.add_cog({0}())
    """
    ext('ext_helper.py', source.format('Other'))
    ext('ext_a.py', source.format('Jobs'))
    other = importlib.import_module('ext_helper').Other
    await bot.add_cog(other())
    await bot.load_extension('ext_a')
    jobs = type(bot.get_cog('Jobs'))
    cls = {'same class': jobs, 'same name': type('Jobs', (jobs,), {}), 'no extension': other}[which]
    old = bot.get_cog(cls.__name__).run._max_concurrency
    ext('ext_a.py', 'raise RuntimeError')
    gates.hold = {'setup'}
    reload = await gates.start(bot.reload_extension('ext_a'))
    await bot.remove_cog(cls.__name__)
    await bot.add_cog(cls())
    assert (bot.get_cog(cls.__name__).run._max_concurrency is old) == shared
    gates.release('setup')
    await outcome(reload)


@pytest.mark.parametrize('how', ['reload', 'add again after a failed reload'])
async def test_new_cogs_have_limits_of_their_own(ext, gates, how):
    """Only a roll-back lets a cog go on with the limits of another one."""
    async with limited(ext) as app:
        bot = app.bot
        if how == 'reload':
            old = bot.get_cog('Jobs')
            await bot.reload_extension('ext_a')
        else:
            await reload_that_fails(app, ext)
            old = bot.get_cog('Jobs')
            await bot.add_cog(type(old)(), override=True)
        new = bot.get_cog('Jobs')
        assert new is not old
        for before, after in zip(old.walk_commands(), new.walk_commands()):
            assert after._buckets is not before._buckets
            assert after._max_concurrency is None or after._max_concurrency is not before._max_concurrency


@pytest.mark.parametrize('end', ['goes back', 'goes back not', 'is cancelled'])
async def test_failed_reload_keeps_no_old_cog_alive(bot, ext, gates, end):
    """Not even as long as the program keeps the error, whose traceback holds the variables of the reload."""
    source = """
    class Jobs(commands.Cog):
        async def cog_load(self):
            if 'load' in gates.hold: await gates.wait('load')
            if 'load' in gates.fail: raise RuntimeError
        @commands.hybrid_command()
        @commands.cooldown(1, 600)
        @commands.max_concurrency(1)
        async def run(self, ctx): pass
    async def setup(bot):
        await bot.add_cog(Jobs())
    """
    ext('ext_a.py', source)
    await bot.load_extension('ext_a')
    old = weakref.ref(bot.get_cog('Jobs'))
    ext('ext_a.py', 'raise RuntimeError')
    gates.hold = {'load'}
    gates.fail = {'load'} if end == 'goes back not' else set()
    reload = await gates.start(bot.reload_extension('ext_a'))
    if end == 'is cancelled':
        reload.cancel()
    else:
        gates.release('load')
    error = None
    try:
        await reload
    except BaseException as exc:
        error = exc
    assert type(error).__name__ == {
        'goes back': 'ExtensionFailed',
        'goes back not': 'RuntimeError',
        'is cancelled': 'CancelledError',
    }[end]
    assert (bot.get_cog('Jobs') is not None) == (end == 'goes back')
    gc.collect()
    assert old() is None


# The help command

HELP = """
class Help(commands.MinimalHelpCommand):
    version = {version}
async def setup(bot):
    bot.help_command = Help()
"""
OWN_CALLBACK = """
    async def command_callback(self, ctx, /, *, command=None):
        await super().command_callback(ctx, command=command)
async def setup"""


@pytest.mark.parametrize('own_callback', [False, True])
@pytest.mark.parametrize('renamed', [False, True])
async def test_unload_removes_the_help_command(bot, ext, own_callback, renamed):
    """Context.send_help would go on using it, and the command too unless it had a callback of its own."""
    source = HELP.format(version=1)
    ext('ext_a.py', source.replace('\nasync def setup', OWN_CALLBACK) if own_callback else source)
    await bot.load_extension('ext_a')
    assert bot.get_command('help') is bot.help_command._command_impl
    if renamed:
        bot.get_command('help').update(name='assist', aliases=['a'])
    await bot.unload_extension('ext_a')
    assert bot.help_command is None
    assert registered(bot, 'ext_a') == {}


async def test_unload_removes_a_help_command_with_a_callback_of_the_extension(bot, ext):
    """Its command goes with the other commands of the extension, so the object may not stay without one."""
    ext('ext_a.py', HELP.format(version=1).replace('\nasync def setup', OWN_CALLBACK))
    await bot.load_extension('ext_a')

    class Mine(bot.extensions['ext_a'].Help): ...

    bot.help_command = Mine()
    await bot.unload_extension('ext_a')
    assert bot.help_command is None and registered(bot, 'ext_a') == {}


async def test_unload_takes_the_help_command_out_of_its_cog(bot, ext):
    ext('ext_a.py', HELP.format(version=1))
    await bot.load_extension('ext_a')
    cog = commands.Cog()
    help_command = bot.help_command
    help_command.cog = cog
    await bot.unload_extension('ext_a')
    assert help_command.cog is None and cog.get_commands() == []


@pytest.mark.parametrize('place', ['bot', 'another extension'])
async def test_unload_keeps_the_help_command_of_somebody_else(bot, ext, place):
    ext('ext_a.py', HELP.format(version=1))
    ext('ext_b.py', HELP.format(version=1))
    await bot.load_extension('ext_a')
    if place == 'bot':
        bot.help_command = commands.MinimalHelpCommand()
    else:
        await bot.load_extension('ext_b')
    mine = bot.help_command
    await bot.unload_extension('ext_a')
    assert bot.help_command is mine and bot.get_command('help') is mine._command_impl


@pytest.mark.parametrize('where', ['cog_unload', 'teardown'])
async def test_extension_can_give_the_old_help_command_back(bot, ext, where):
    source = """
    class Help(commands.MinimalHelpCommand): pass
    class Cog(commands.Cog):
        def __init__(self, bot):
            self.bot, self.old = bot, bot.help_command
            bot.help_command = Help()
            bot.help_command.cog = self
        async def WHERE(self, *args):
            self.bot.help_command = self.old
    async def setup(bot):
        global cog
        cog = Cog(bot)
        await bot.add_cog(cog)
    """
    source = source.replace('WHERE', where)
    if where == 'teardown':
        source += 'async def teardown(bot): await cog.teardown()\n    '
    ext('ext_a.py', source)
    bot.help_command = old = commands.DefaultHelpCommand()
    for _ in range(2):
        await bot.load_extension('ext_a')
        assert bot.help_command is not old
        await bot.unload_extension('ext_a')
        assert bot.help_command is old and bot.get_command('help') is old._command_impl


async def test_reload_replaces_the_help_command(bot, ext):
    ext('ext_a.py', HELP.format(version=1))
    await bot.load_extension('ext_a')
    ext('ext_a.py', HELP.format(version=2))
    await bot.reload_extension('ext_a')
    assert bot.help_command.version == 2
    # The roll-back brings it back too
    ext('ext_a.py', HELP.format(version=3) + '    raise RuntimeError\n')
    with pytest.raises(commands.ExtensionFailed):
        await bot.reload_extension('ext_a')
    assert bot.help_command.version == 2
    assert bot.get_command('help') is bot.help_command._command_impl


async def test_failed_load_leaves_no_help_command(bot, ext):
    ext('ext_a.py', HELP.format(version=1) + '    raise RuntimeError\n')
    with pytest.raises(commands.ExtensionFailed):
        await bot.load_extension('ext_a')
    assert bot.help_command is None and registered(bot, 'ext_a') == {}


async def test_help_command_is_removed_if_an_override_fails(ext):
    class Bot(commands.Bot):
        def remove_command(self, name, /):
            raise RuntimeError

    bot = make_bot(Bot)
    ext('ext_a.py', HELP.format(version=1))
    await bot.load_extension('ext_a')
    with pytest.raises(RuntimeError):
        await bot.unload_extension('ext_a')
    assert bot.help_command is None and registered(bot, 'ext_a') == {}
