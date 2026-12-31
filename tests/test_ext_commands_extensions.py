"""Loading, unloading and reloading extensions, also if something fails, is cancelled, or happens at the same time."""

from __future__ import annotations

import asyncio
import gc
import sys
import weakref

import pytest

from discord.ext import commands

from extension_files import bot, cancel, ext, finish, gates, make_bot, outcome, registered  # noqa: F401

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


def group_tree(bot):
    """Every name and alias of a text command, and every slash command, with the object behind it."""

    def walk(prefix, table):
        for name, command in table.items():
            yield f'{prefix}{name}', command
            yield from walk(f'{prefix}{name} ', getattr(command, 'all_commands', {}))

    return dict(walk('', bot.all_commands)), {c.qualified_name: c for c in bot.tree.walk_commands()}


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
        gates.fail.add(f'{what} {when}')
        with pytest.raises(RuntimeError, match=f'{what} {when}'):
            await getattr(bot, f'{operation}_extension')('ext_a')
    assert registered(bot, 'ext_a') == (before if operation == 'reload' else {})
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


# ---- modules


async def test_reload_reads_submodules_again(bot, ext):
    ext('ext_p/__init__.py', 'async def setup(bot):\n    from .cog import C\n    await bot.add_cog(C())\n')
    ext('ext_p/cog.py', 'class C(commands.Cog):\n    version = 1\n')
    await bot.load_extension('ext_p')
    ext('ext_p/cog.py', 'class C(commands.Cog):\n    version = 2\n')
    await bot.reload_extension('ext_p')
    assert bot.cogs['C'].version == 2
    await bot.unload_extension('ext_p')
    assert registered(bot, 'ext_p') == {}


# ---- memory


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
