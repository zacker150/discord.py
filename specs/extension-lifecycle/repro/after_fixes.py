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
from repro_lifecycle import FILLED_GROUPS, GROUPS, GUILD, TWO_COGS, bot, cancel, ext, gates, leftovers, names, outcome  # noqa: E402, F401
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
            gates.calls += 1
            if gates.calls > 20: return awaitable.close()  # it would never end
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


async def test_setup_of_a_reload_may_not_load_its_own_name(bot, ext, gates):
    ext('lcx_a.py', EMPTY)
    await bot.load_extension('lcx_a')
    ext(
        'lcx_a.py',
        """
        async def setup(bot):
            gates.calls += 1
            if gates.calls > 5: return  # it would never end
            try: await bot.load_extension('lcx_a')
            except commands.ExtensionAlreadyLoaded as e: gates.log.append(str(e))
            else: gates.log.append('loaded twice')
        """,
    )
    await bot.reload_extension('lcx_a')
    assert gates.log == ["Extension 'lcx_a' is still being loaded, unloaded or reloaded."]


@pytest.mark.parametrize('where', ['one.load', 'one.unload'])
async def test_refusal_says_why(bot, ext, gates, where):
    gates.hold = set()
    ext('lcx_a.py', TWO_COGS.format(version=1))
    await bot.load_extension('lcx_a')
    gates.hold = {where.rpartition('.')[2]}
    task = asyncio.create_task(bot.reload_extension('lcx_a'))
    await gates.until(where)
    for method, error in [
        (bot.load_extension, commands.ExtensionAlreadyLoaded),
        (bot.unload_extension, commands.ExtensionNotLoaded),
        (bot.reload_extension, commands.ExtensionNotLoaded),
    ]:
        with pytest.raises(error, match="'lcx_a' is still being loaded, unloaded or reloaded") as info:
            await method('lcx_a')
        assert info.value.name == 'lcx_a'
    await cancel(task)
    with pytest.raises(commands.ExtensionNotLoaded, match='has not been loaded'):
        await bot.unload_extension('lcx_a')


async def test_refusal_has_no_mention(bot, ext, gates):
    """Like the other messages of ExtensionError."""
    ext('lcx_@everyone.py', "async def setup(bot): await gates.wait('setup')\n")
    task = asyncio.create_task(bot.load_extension('lcx_@everyone'))
    await gates.until('setup')
    with pytest.raises(commands.ExtensionAlreadyLoaded, match='is still being loaded') as info:
        await bot.load_extension('lcx_@everyone')
    assert '@everyone' not in str(info.value)
    assert info.value.name == 'lcx_@everyone'
    await cancel(task)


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


ONE_COG = """
VERSION = {version}
class One(commands.Cog): pass
async def setup(bot):
    await bot.add_cog(One())
    if gates.hold:
        await gates.wait('setup {version}')
"""


async def test_cancelled_reload_runs_no_setup(bot, ext, gates):
    """Whatever made the new setup hang can also hang the old one, and then a time limit would do nothing."""
    gates.hold = set()
    ext('lcx_a.py', ONE_COG.format(version=1))
    await bot.load_extension('lcx_a')
    ext('lcx_a.py', ONE_COG.format(version=2))
    gates.hold = {'setup'}
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(bot.reload_extension('lcx_a'), 0.05)
    assert gates.log == ['setup 2']
    assert leftovers(bot, 'lcx_a') == {}
    gates.hold = set()
    await bot.load_extension('lcx_a')


async def test_cancelled_roll_back(bot, ext, gates):
    """The new version fails, and the old setup is cancelled."""
    gates.hold = set()
    ext('lcx_a.py', ONE_COG.format(version=1))
    await bot.load_extension('lcx_a')
    ext('lcx_a.py', 'raise RuntimeError')
    gates.hold = {'setup'}
    task = asyncio.create_task(bot.reload_extension('lcx_a'))
    await gates.until('setup 1')
    await cancel(task)
    assert task.cancelled()
    assert leftovers(bot, 'lcx_a') == {}


STUCK = """
def stuck(name):
    async def cog_unload(self):
        gates.log.append(f'{name} starts')
        await gates.wait(name)
    return type(name, (commands.Cog,), {'cog_unload': cog_unload, '__module__': __name__})
async def setup(bot):
    for name in NAMES: await bot.add_cog(stuck(name)())
"""


@pytest.mark.parametrize('where', ['one.load', 'one.unload', 'teardown'])
async def test_task_that_never_ends_is_closed(bot, ext, gates, where):
    """When the program ends, Python closes the coroutines that are left, outside of the context of their task."""
    gates.hold = set()
    ext('lcx_a.py', TWO_COGS.format(version=1))
    await bot.load_extension('lcx_a')
    gates.hold = {where.rpartition('.')[2]}
    task = asyncio.create_task(bot.reload_extension('lcx_a'))
    await gates.until(where)
    task.get_coro().close()  # raises what Python would print
    await cancel(task)


async def test_first_cancel_ends_one_hook(bot, ext, gates):
    """The hooks after it run to their end. An error of teardown is ignored, as always."""
    ext(
        'lcx_a.py',
        "NAMES = ['A', 'B']\n"
        + STUCK
        + "async def teardown(bot):\n    await gates.wait('teardown')\n    raise RuntimeError\n",
    )
    await bot.load_extension('lcx_a')
    task = asyncio.create_task(bot.unload_extension('lcx_a'))
    await gates.until('A')
    task.cancel()
    for name in ('B', 'teardown'):
        await gates.until(name)
        await asyncio.sleep(0.05)
        assert not task.done() and gates.log[-1] == name
        gates.release(name)
    await asyncio.wait([task], timeout=5)
    assert task.cancelled()
    assert leftovers(bot, 'lcx_a') == {}


async def test_errors(bot, ext, gates):
    """What the caller sees when clean-up hooks or the roll-back fail."""
    ext('lcx_a.py', 'async def setup(bot): pass\nasync def teardown(bot): raise RuntimeError\n')
    await bot.load_extension('lcx_a')
    await bot.unload_extension('lcx_a')

    ext('lcx_b.py', "async def setup(bot):\n    if gates.fail: raise RuntimeError('old')\n")
    await bot.load_extension('lcx_b')
    ext('lcx_b.py', "async def setup(bot): raise RuntimeError('new')\n")
    gates.fail.add('setup')
    with pytest.raises(RuntimeError, match='old') as info:
        await bot.reload_extension('lcx_b')
    # the traceback also shows why there was a roll-back
    assert str(info.value.__context__.original) == 'new'


async def test_second_cancel_ends_the_clean_up(bot, ext, gates):
    """Every hook waits forever. The first cancellation ends one of them, the second one all others."""
    ext(
        'lcx_p/__init__.py',
        "NAMES = ['A', 'B', 'C']\n" + STUCK + "async def teardown(bot): await bot.unload_extension('lcx_p.child')\n",
    )
    ext('lcx_p/child.py', "NAMES = ['D', 'E']\n" + STUCK + "async def teardown(bot): await gates.wait('teardown')\n")
    await bot.load_extension('lcx_p')
    await bot.load_extension('lcx_p.child')
    task = asyncio.create_task(bot.unload_extension('lcx_p'))
    await gates.until('A')
    task.cancel()
    await gates.until('B')
    assert not task.done()
    task.cancel()
    await asyncio.wait([task], timeout=5)
    assert task.cancelled()
    # each hook began, so it could stop its background tasks
    assert [entry for entry in gates.log if 'starts' in entry] == [f'{name} starts' for name in 'ABCDE']
    assert gates.log[-1] == 'teardown'
    assert leftovers(bot, 'lcx_p') == {}


async def test_second_cancel_in_a_nested_unload(bot, ext, gates):
    """The second cancellation arrives while teardown unloads another extension."""
    ext('lcx_a.py', "NAMES = ['A']\n" + STUCK + "async def teardown(bot): await bot.unload_extension('lcx_b')\n")
    ext('lcx_b.py', "NAMES = ['B', 'C', 'D']\n" + STUCK)
    await bot.load_extension('lcx_a')
    await bot.load_extension('lcx_b')
    task = asyncio.create_task(bot.unload_extension('lcx_a'))
    for name in 'AB':
        await gates.until(name)
        task.cancel()
    await asyncio.wait([task], timeout=5)
    assert task.cancelled()
    assert leftovers(bot, 'lcx_a') == leftovers(bot, 'lcx_b') == {}


async def test_clean_up_leaves_the_task_as_it_was(bot, ext, gates):
    """The clean-up cancels its own task to interrupt hooks. The caller must not notice."""
    ext('lcx_a.py', "NAMES = ['A', 'B', 'C']\n" + STUCK + "async def teardown(bot): gates.log.append('teardown')\n")
    await bot.load_extension('lcx_a')
    after = []

    async def caller():
        try:
            await bot.unload_extension('lcx_a')
        except asyncio.CancelledError:
            after.append(getattr(asyncio.current_task(), 'cancelling', lambda: 2)())
            await asyncio.sleep(0.05)
            after.append('awaited')

    task = asyncio.create_task(caller())
    for name in 'AB':
        await gates.until(name)
        task.cancel()
    await finish(task)
    assert after == [2, 'awaited']
    assert gates.log[-1] == 'teardown'


@pytest.mark.skipif(sys.version_info < (3, 11), reason='asyncio can not tell these from real cancellations')
async def test_hooks_that_raise_cancelled_error_do_not_interrupt_others(bot, ext, gates):
    """cog_unload often cancels a task of its own and awaits it."""
    worker = """
async def forever(): await asyncio.Event().wait()
def worker(name):
    async def cog_load(self):
        self.task = asyncio.create_task(forever())
    async def cog_unload(self):
        self.task.cancel()
        await self.task
    return type(name, (commands.Cog,), {'cog_load': cog_load, 'cog_unload': cog_unload, '__module__': __name__})
async def setup(bot):
    for name in 'ABC': await bot.add_cog(worker(name)())
async def teardown(bot):
    await gates.wait('teardown')
    gates.log.append('end of teardown')
"""
    ext('lcx_a.py', 'import asyncio\n' + worker)
    await bot.load_extension('lcx_a')
    task = asyncio.create_task(bot.unload_extension('lcx_a'))
    await gates.until('teardown')
    await asyncio.sleep(0.05)
    gates.release('teardown')
    await asyncio.wait([task], timeout=5)
    assert gates.log[-1] == 'end of teardown'
    assert leftovers(bot, 'lcx_a') == {}


async def test_a_task_of_a_hook_has_its_own_cancellations(bot, ext, gates):
    """teardown is cancelled twice and leaves the unload of another extension to a task."""
    ext('lcx_a.py', "NAMES = ['A', 'B']\n" + STUCK + 'async def teardown(bot): gates.start()\n')
    ext('lcx_b.py', "NAMES = ['C', 'D']\n" + STUCK)
    await bot.load_extension('lcx_a')
    await bot.load_extension('lcx_b')
    started = []
    gates.start = lambda: started.append(asyncio.create_task(bot.unload_extension('lcx_b')))
    task = asyncio.create_task(bot.unload_extension('lcx_a'))
    for name in 'AB':
        await gates.until(name)
        task.cancel()
    await asyncio.wait([task], timeout=5)
    await gates.until('C')
    started[0].cancel()
    await gates.until('D')
    await asyncio.sleep(0.05)
    assert not started[0].done()
    gates.release('D')
    await asyncio.wait(started, timeout=5)
    assert started[0].cancelled()


async def test_old_cancellations_do_not_interrupt_hooks(bot, ext, gates):
    """A task that ignored two cancellations earlier is still counted as cancelled twice by asyncio."""
    ext('lcx_a.py', "NAMES = ['A', 'B']\n" + STUCK)
    await bot.load_extension('lcx_a')

    async def caller():
        for _ in range(2):
            asyncio.current_task().cancel()
            try:
                await asyncio.sleep(0)
            except asyncio.CancelledError:
                pass
        await bot.unload_extension('lcx_a')

    task = asyncio.create_task(caller())
    for name in 'AB':
        await gates.until(name)
        gates.release(name)
    await finish(task)
    assert leftovers(bot, 'lcx_a') == {}


async def test_cancelled_cog_load_leaves_no_group(bot, gates):
    class G(commands.GroupCog, name='g'):
        async def cog_load(self):
            await gates.wait('load')

        async def cog_unload(self):
            gates.log.append('unload')

        @app_commands.command()
        async def sub(self, interaction): ...

    task = asyncio.create_task(bot.add_cog(G()))
    await gates.until('load')
    await cancel(task)
    assert task.cancelled()
    # cog_load did not finish, so there is nothing for cog_unload to undo
    assert (leftovers(bot), gates.log) == ({}, ['load'])


# ---- command groups


def group_tree(bot):
    """Every name and alias of a text command, and every slash command, with the object behind it."""

    def walk(prefix, table):
        for name, command in table.items():
            yield f'{prefix}{name}', command
            yield from walk(f'{prefix}{name} ', getattr(command, 'all_commands', {}))

    return dict(walk('', bot.all_commands)), {c.qualified_name: c for c in bot.tree.walk_commands()}


async def fail_to_reload(bot, ext, source):
    """The old version has to come back with the same commands. Returns the names of the text and slash commands."""
    before = group_tree(bot)
    ext('lcx_a.py', source + '\nraise RuntimeError\n')
    for _ in range(2):  # a roll-back can itself be rolled back to
        assert await outcome(bot.reload_extension('lcx_a')) == 'ExtensionFailed'
        assert group_tree(bot) == before
        assert list(bot.extensions)[-1] == 'lcx_a'
    ext('lcx_a.py', source)
    await bot.reload_extension('lcx_a')
    after = group_tree(bot)
    for old, new in zip(before, after):
        assert not {id(command) for command in old.values()} & {id(command) for command in new.values()}
    return sorted(after[0]), sorted(after[1])


async def test_groups_filled_by_decorators_and_setup(bot, ext, gates):
    """Nested groups and aliases, where both add something to the same group."""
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
    ext('lcx_a.py', source)
    await bot.load_extension('lcx_a')
    text, slash = await fail_to_reload(bot, ext, source)
    role = ['', ' add', ' m', ' plus', ' remove']
    inside = ['', ' B2', ' b', ' ban', ' extra', ' extra one', ' extra two']
    inside += [f' {name}{rest}' for name in ('r', 'role') for rest in role]
    assert (text, slash) == (sorted(group + rest for group in ('a', 'admin') for rest in inside), [])


async def test_hybrid_groups_filled_by_decorators_and_setup(bot, ext, gates):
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
    ext('lcx_a.py', source)
    await bot.load_extension('lcx_a')
    both = ['', ' nested', ' nested one', ' nested two', ' sub', ' three']
    assert await fail_to_reload(bot, ext, source) == (
        sorted(f'mixed{rest}' for rest in [*both, ' s', ' text']),
        sorted(f'mixed{rest}' for rest in [*both, ' show', ' slash']),
    )


async def test_setup_replaces_a_subcommand(bot, ext, gates):
    """setup uses the names of decorated subcommands for new objects. These win."""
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
    ext('lcx_a.py', source)
    await bot.load_extension('lcx_a')
    before = bot.get_command('admin').all_commands.copy()
    ext('lcx_a.py', 'raise RuntimeError')
    assert await outcome(bot.reload_extension('lcx_a')) == 'ExtensionFailed'
    after = bot.get_command('admin').all_commands
    # "b" belonged to the first "ban", so it is gone with it
    assert (sorted(before), sorted(after)) == (['b', 'ban', 'k', 'kick', 'mute'], ['ban', 'k', 'kick', 'mute'])
    assert after['ban'].extras == after['k'].extras == {'call': 2}
    assert (after['kick'], after['mute']) == (before['kick'], before['mute'])


async def test_roll_back_in_which_setup_updates_the_groups(bot, ext, gates):
    """Command.update gives a group new dictionaries for its subcommands."""
    source = GROUPS.replace(
        'async def setup(bot):',
        """async def setup(bot):
    gates.calls += 1
    if gates.calls > 1:
        admin.update(help='new')
        mixed.update(help='new')""",
    )
    ext('lcx_a.py', source)
    await bot.load_extension('lcx_a')
    before = names(bot)
    ext('lcx_a.py', 'raise RuntimeError')
    assert await outcome(bot.reload_extension('lcx_a')) == 'ExtensionFailed'
    assert names(bot) == before == (['admin', 'admin ban', 'mixed', 'mixed sub'], ['mixed', 'mixed sub'])


async def test_subcommand_of_another_extension(bot, ext, gates):
    ext('lcx_a.py', GROUPS)
    ext(
        'lcx_b.py',
        """
        @commands.command()
        async def extra(ctx): pass
        async def setup(bot): bot.get_command('admin').add_command(extra)
        """,
    )
    await bot.load_extension('lcx_a')
    await bot.load_extension('lcx_b')
    before = group_tree(bot)
    assert 'admin extra' in before[0]
    ext('lcx_a.py', 'raise RuntimeError')
    assert await outcome(bot.reload_extension('lcx_a')) == 'ExtensionFailed'
    assert group_tree(bot) == before


async def test_put_back_that_raises_is_a_failed_roll_back(bot, ext, gates):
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
    ext('lcx_a.py', source)
    await bot.load_extension('lcx_a')
    gates.fail.add('put back')
    ext('lcx_a.py', "raise ValueError('new')")
    with pytest.raises(RuntimeError, match='full') as info:
        await bot.reload_extension('lcx_a')
    assert str(info.value.__context__.original) == 'new'
    assert leftovers(bot, 'lcx_a') == {}


async def test_group_survives_an_unload_that_fails_halfway(ext, gates):
    """An overridden remove_command refuses the group. The extension stays loaded, so the group has to stay whole."""

    class Bot(commands.Bot):
        def remove_command(self, name, /):
            if gates.fail:
                raise RuntimeError(name)
            return super().remove_command(name)

    bot = Bot('!', intents=discord.Intents.none(), help_command=None)
    ext('lcx_a.py', GROUPS)
    await bot.load_extension('lcx_a')
    before = group_tree(bot)
    for operation in (bot.unload_extension, bot.reload_extension):
        gates.fail.add('remove')
        assert await outcome(operation('lcx_a')) == 'RuntimeError'
        gates.fail.clear()
        assert (list(bot.extensions), group_tree(bot)) == (['lcx_a'], before)


@pytest.mark.parametrize('fails', [False, True])
async def test_error_or_cancellation_while_groups_are_unloaded(bot, ext, gates, fails):
    """A cog_unload before the groups are removed. An error brings everything back, a cancellation nothing."""
    ext(
        'lcx_a.py',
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

    if fails:
        bot.remove_cog = failing
    await bot.load_extension('lcx_a')
    before = group_tree(bot)
    task = asyncio.create_task(bot.reload_extension('lcx_a'))
    await gates.until('unload')
    if fails:
        gates.release('unload')
        assert await outcome(finish(task)) == 'RuntimeError'
        assert (group_tree(bot), gates.log) == (before, ['load', 'unload', 'load'])
    else:
        await cancel(task)
        assert task.cancelled()
        assert (leftovers(bot, 'lcx_a'), gates.log) == ({}, ['load', 'unload'])


@pytest.mark.parametrize('how', ['reload', 'unload'])
async def test_group_object_that_outlives_its_module(bot, ext, gates, how):
    """An unload empties the groups, so that setup of the next version can fill the same object again."""
    source = """
@commands.group()
async def admin(ctx): pass
@commands.command()
async def ban(ctx): pass
async def setup(bot):
    gates.group = getattr(gates, 'group', admin)
    gates.group.add_command(ban)
    bot.add_command(gates.group)
"""
    ext('lcx_a.py', source)
    await bot.load_extension('lcx_a')
    if how == 'reload':
        await bot.reload_extension('lcx_a')
    else:
        await bot.unload_extension('lcx_a')
        await bot.load_extension('lcx_a')
    assert names(bot) == (['admin', 'admin ban'], [])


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


async def test_nested_extension_that_is_being_loaded(bot, ext, gates):
    """lcx_p is unloaded while lcx_p.child is in setup and not listed yet."""
    gates.hold = {'load'}
    ext('lcx_p/__init__.py', EMPTY)
    ext('lcx_p/child.py', TWO_COGS.format(version=1))
    await bot.load_extension('lcx_p')
    task = asyncio.create_task(bot.load_extension('lcx_p.child'))
    await gates.until('one.load')
    gates.release('one.load')
    await gates.until('two.load')
    await bot.unload_extension('lcx_p')
    gates.release('two.load')
    await task
    assert sorted(bot.cogs) == ['One', 'Two']
    assert sys.modules['lcx_p.child'] is bot.extensions['lcx_p.child']


async def test_limit_one_module_for_two_extensions(bot, ext, gates):
    """lcx_p adds a cog from lcx_p.part, which is an extension too. The cog counts as part of lcx_p.part."""
    ext('lcx_p/__init__.py', 'from .part import Shared\nasync def setup(bot): await bot.add_cog(Shared())\n')
    ext('lcx_p/part.py', 'class Shared(commands.Cog): pass\n' + EMPTY)
    await bot.load_extension('lcx_p')
    await bot.load_extension('lcx_p.part')
    await bot.unload_extension('lcx_p')
    assert list(bot.cogs) == ['Shared']
    await bot.unload_extension('lcx_p.part')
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


@pytest.mark.parametrize('source', [GROUPS, FILLED_GROUPS])
async def test_groups_are_collected(bot, ext, gates, source):
    ext('lcx_a.py', source)
    await bot.load_extension('lcx_a')
    commands_ = [bot.get_command(name) for name in ('admin', 'admin ban', 'mixed', 'mixed sub')]
    refs = [weakref.ref(command) for command in commands_] + [weakref.ref(bot.extensions['lcx_a'])]
    del commands_
    await bot.unload_extension('lcx_a')
    gc.collect()
    assert leftovers(bot, 'lcx_a') == {}
    assert [ref() for ref in refs] == [None] * 5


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

    hybrid = bot.get_command('long')
    assert bot.remove_command('short') is hybrid
    assert bot.tree.get_command('short') is short
    assert bot.get_command('long') is hybrid
    assert bot.tree.get_command('long') is hybrid.app_command


# ---- Command.update, which gives a hybrid command a new slash half while the command tree keeps the old one


class Hybrids(commands.Cog):
    @commands.hybrid_command(aliases=['o'])
    async def one(self, ctx): ...

    @commands.hybrid_group(aliases=['m'], fallback='show')
    async def many(self, ctx): ...

    @commands.hybrid_command(aliases=['l'])
    @app_commands.guilds(GUILD)
    async def local(self, ctx): ...


HYBRIDS = ('one', 'many', 'local')


async def add_hybrids(bot, how):
    """Registers new hybrid commands and returns them, and a coroutine function that removes them all."""
    cog = Hybrids()
    if how == 'cog':
        await bot.add_cog(cog)
        return cog.get_commands(), lambda: bot.remove_cog('Hybrids')

    async def remove():
        for name in HYBRIDS:
            bot.remove_command(name)

    for command in cog.get_commands():
        bot.add_command(command)
    return cog.get_commands(), remove


@pytest.mark.parametrize('how', ['command', 'cog'])
@pytest.mark.parametrize('updates', [1, 2])
async def test_removal_after_update(bot, gates, how, updates):
    updated, remove = await add_hybrids(bot, how)
    before = leftovers(bot)
    assert (before['global app commands'], before['guild app commands']) == (['many', 'one'], ['local'])
    for _ in range(updates):
        for command in updated:
            command.update(help='new')
    for alias in 'oml':
        bot.remove_command(alias)
    assert leftovers(bot) == {**before, 'commands': sorted(HYBRIDS)}
    await remove()
    assert leftovers(bot) == {}
    await add_hybrids(bot, how)
    assert leftovers(bot) == before


@pytest.mark.parametrize('how', ['command', 'cog'])
async def test_removal_after_update_keeps_foreign_slash_commands(bot, gates, how):
    """Somebody replaced the slash halves by commands of their own."""
    updated, remove = await add_hybrids(bot, how)
    foreign = {}
    for command in updated:
        command.update(help='new')
        guild = GUILD if command.name == 'local' else None
        foreign[command.name] = app_commands.Command(name=command.name, description='...', callback=slash_callback)
        bot.tree.add_command(foreign[command.name], guild=guild, override=True)
    await remove()
    assert leftovers(bot) == {'global app commands': ['many', 'one'], 'guild app commands': ['local']}
    for name, command in foreign.items():
        assert bot.tree.get_command(name, guild=GUILD if name == 'local' else None) is command


async def slash_callback(interaction: discord.Interaction): ...


@pytest.mark.parametrize('how', ['command', 'cog'])
async def test_removal_after_the_new_slash_half_was_registered(bot, gates, how):
    """The usual way to show an update in Discord. A second update then makes a third one."""
    updated, remove = await add_hybrids(bot, how)
    for command in updated:
        command.update(help='new')
        guild = GUILD if command.name == 'local' else None
        bot.tree.add_command(command.app_command, guild=guild, override=True)
        command.update(help='newer')
    await remove()
    assert leftovers(bot) == {}


@pytest.mark.parametrize('changes', [{'name': 'new'}, {'name': 'new', 'aliases': ['one']}, {'aliases': ['x']}])
async def test_removal_by_the_registered_name(bot, gates, changes):
    """The bot keeps the names that a command had when it was added."""
    (command, *_), _ = await add_hybrids(bot, 'command')
    command.update(**changes)
    if changes.get('aliases') != ['one']:
        bot.remove_command('o')
        assert bot.get_command('one') is command and bot.tree.get_command('one')
    bot.remove_command('one')
    assert bot.get_command('one') is None and bot.tree.get_command('one') is None


async def test_removal_by_the_registered_name_leaves_old_aliases(bot, gates):
    (command, *_), _ = await add_hybrids(bot, 'command')
    command.update(aliases=[])
    bot.remove_command('one')
    assert bot.get_command('o') is command and bot.tree.get_command('one') is None


async def test_removal_from_a_case_insensitive_bot(gates):
    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None, case_insensitive=True)
    await add_hybrids(bot, 'command')
    bot.remove_command('ONE')
    assert bot.get_command('one') is None and bot.tree.get_command('one') is None


@pytest.mark.parametrize('how', ['remove_cog', 'fails', 'unload', 'reload'])
async def test_renamed_commands_are_removed(bot, ext, gates, how):
    """The names of the commands changed after they were added, so only the objects tell who owns what."""
    ext(
        'lcx_a.py',
        """
        import discord
        @commands.hybrid_command(aliases=['t'])
        async def top(ctx): pass
        class Names(commands.Cog):
            @commands.hybrid_command(aliases=['o'])
            async def one(self, ctx): pass
            @commands.hybrid_group(aliases=['m'])
            async def many(self, ctx): pass
            @commands.command(aliases=['p'])
            async def plain(self, ctx): pass
            @app_commands.command()
            async def slash(self, interaction: discord.Interaction): pass
        async def setup(bot):
            bot.add_command(top)
            await bot.add_cog(Names())
        """,
    )
    if how == 'fails':
        # the slash command of the cog is taken, and its hybrid commands are renamed before that is noticed
        add_command = bot.tree.add_command

        def rename_and_fail(command, **kwargs):
            if command.name == 'slash':
                for name in ('one', 'many', 'plain'):
                    bot.get_command(name).update(name=f'new-{name}', aliases=[])
                raise app_commands.CommandAlreadyRegistered('slash', None)
            add_command(command, **kwargs)

        bot.tree.add_command = rename_and_fail
        assert await outcome(bot.load_extension('lcx_a')) == 'ExtensionFailed'
        assert leftovers(bot, 'lcx_a') == {}
        return
    await bot.load_extension('lcx_a')
    before = leftovers(bot, 'lcx_a')
    for name in ('one', 'many', 'plain', 'top'):
        bot.get_command(name).update(name=f'new-{name}', aliases=[])

    @bot.command(name='new-plain')
    async def foreign(ctx): ...

    if how == 'remove_cog':
        await bot.remove_cog('Names')
        assert leftovers(bot)['commands'] == ['new-plain', 't', 'top']
        assert leftovers(bot)['global app commands'] == ['top']
    elif how == 'unload':
        await bot.unload_extension('lcx_a')
        assert leftovers(bot, 'lcx_a') == {'commands': ['new-plain']}
    else:
        await bot.reload_extension('lcx_a')
        assert leftovers(bot, 'lcx_a') == {**before, 'commands': sorted([*before['commands'], 'new-plain'])}
    assert bot.get_command('new-plain') is foreign


async def test_update_of_subcommands(bot, gates):
    """A hybrid group removes the slash half of a subcommand itself."""

    @bot.hybrid_group()
    async def outer(ctx): ...

    @outer.group()
    async def inner(ctx): ...

    @inner.command()
    async def deep(ctx): ...

    @outer.command()
    async def leaf(ctx): ...

    leaf.update(help='new')
    deep.update(help='new')
    inner.remove_command('deep')
    outer.remove_command('leaf')
    assert names(bot) == (['outer', 'outer inner'], ['outer', 'outer inner'])
    inner.update(help='new')
    outer.remove_command('inner')
    assert names(bot) == (['outer'], ['outer'])
    outer.update(help='new')
    bot.remove_command('outer')
    assert leftovers(bot) == {}


async def test_update_in_a_group_cog(bot, gates):
    """Here the slash halves belong to the group of the cog, which stays until the cog is removed."""

    class Mixed(commands.GroupCog, group_name='mixed'):
        @commands.hybrid_command()
        async def one(self, ctx): ...

    await bot.add_cog(Mixed())
    bot.get_command('one').update(help='new')
    bot.remove_command('one')
    assert [command.qualified_name for command in bot.tree.walk_commands()] == ['mixed', 'mixed one']
    await bot.remove_cog('Mixed')
    assert leftovers(bot) == {}


async def test_removal_keeps_what_was_put_into_a_guild_by_hand(bot, gates):
    """As without the patch: only the guilds of the command itself count."""
    _, remove = await add_hybrids(bot, 'command')
    bot.tree.copy_global_to(guild=GUILD)
    await remove()
    assert leftovers(bot) == {'guild app commands': ['many', 'one']}


async def test_slash_half_of_the_user(bot, gates):
    @commands.hybrid_command()
    async def one(ctx): ...

    one.app_command = app_commands.Command(name='one', description='...', callback=slash_callback)
    bot.add_command(one)
    bot.remove_command('one')
    assert leftovers(bot) == {}


async def test_a_failed_hybrid_command_leaves_nothing(bot, gates):
    @bot.tree.command()
    async def taken(interaction): ...

    @commands.hybrid_command(name='taken', aliases=['t'])
    async def loses(ctx): ...

    with pytest.raises(app_commands.CommandAlreadyRegistered):
        bot.add_command(loses)
    assert leftovers(bot) == {'global app commands': ['taken']}
    assert bot.tree.get_command('taken') is taken
