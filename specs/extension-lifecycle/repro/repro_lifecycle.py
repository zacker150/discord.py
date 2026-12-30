"""Reproductions for the bugs listed in ../README.md, against the real library.

Run: python -m pytest specs/extension-lifecycle/repro/repro_lifecycle.py

Each test asserts the CORRECT behavior, so a test named after a bug fails until that bug is fixed.
The tests named test_control_* pass today. Nothing is faked: a Bot needs no network until it logs in.
"""

from __future__ import annotations

import asyncio
import sys
import textwrap
import types

import pytest

import discord
from discord import app_commands
from discord.ext import commands

pytestmark = pytest.mark.asyncio

GUILD = discord.Object(id=1)


class Gates:
    """What the extensions under test talk to: a call log, and events they wait for."""

    def __init__(self):
        self.log = []
        self.reached = {}
        self.open = {}
        self.fail = set()
        self.calls = 0

    def _event(self, table, name):
        return table.setdefault(name, asyncio.Event())

    async def wait(self, name):
        """Suspend here until the test calls release(name). Gives up after 5 seconds, so a broken test ends."""
        self.log.append(name)
        self._event(self.reached, name).set()
        await asyncio.wait_for(self._event(self.open, name).wait(), 5)

    async def until(self, name):
        await asyncio.wait_for(self._event(self.reached, name).wait(), 5)

    def release(self, name):
        self._event(self.open, name).set()


@pytest.fixture
def gates(monkeypatch):
    module = types.ModuleType('lifecycle_gates')
    module.gates = Gates()
    monkeypatch.setitem(sys.modules, 'lifecycle_gates', module)
    return module.gates


@pytest.fixture
def ext(tmp_path, monkeypatch, gates):
    """Writes an extension file. Bytecode is off so a rewritten file is always reread."""
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(sys, 'dont_write_bytecode', True)
    before = set(sys.modules)

    def write(path, source):
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        header = 'from discord import app_commands\nfrom discord.ext import commands\nfrom lifecycle_gates import gates\n'
        file.write_text(header + textwrap.dedent(source))
        import importlib

        importlib.invalidate_caches()

    yield write
    for name in set(sys.modules) - before:
        if name.startswith('lcx'):
            del sys.modules[name]


@pytest.fixture
def bot():
    return commands.Bot('!', intents=discord.Intents.none(), help_command=None)


def leftovers(bot, name=None):
    """Everything registered on the bot, by kind, and the extension's entries in sys.modules."""
    found = {
        'cogs': sorted(bot.cogs),
        'extensions': sorted(bot.extensions),
        'commands': sorted(bot.all_commands),
        'listeners': sorted(k for k, v in bot.extra_events.items() if v),
        'checks': len(bot._checks) + len(bot._check_once),
        'global app commands': sorted(c.name for c in bot.tree.get_commands()),
        'guild app commands': sorted(c.name for c in bot.tree.get_commands(guild=GUILD)),
        'modules': sorted(m for m in sys.modules if name and (m == name or m.startswith(name + '.'))),
    }
    return {k: v for k, v in found.items() if v}


async def outcome(awaitable):
    try:
        await awaitable
    except BaseException as e:
        return type(e).__name__
    return 'ok'


async def cancel(task):
    task.cancel()
    await asyncio.wait([task])


TWO_COGS = """
VERSION = {version!r}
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


# ---- controls


async def test_control_load_unload_reload(bot, ext, gates):
    gates.hold = set()
    ext('lcx_a.py', TWO_COGS.format(version=1))
    await bot.load_extension('lcx_a')
    ext('lcx_a.py', TWO_COGS.format(version=2))
    await bot.reload_extension('lcx_a')
    assert bot.extensions['lcx_a'].VERSION == 2
    assert sorted(bot.cogs) == ['One', 'Two']
    await bot.unload_extension('lcx_a')
    assert leftovers(bot, 'lcx_a') == {}


async def test_control_failed_reload_restores_old(bot, ext, gates):
    gates.hold = set()
    ext('lcx_a.py', TWO_COGS.format(version=1))
    await bot.load_extension('lcx_a')
    before = leftovers(bot, 'lcx_a')
    ext('lcx_a.py', TWO_COGS.format(version=2) + '\nraise RuntimeError\n')
    assert await outcome(bot.reload_extension('lcx_a')) == 'ExtensionFailed'
    assert bot.extensions['lcx_a'].VERSION == 1
    assert leftovers(bot, 'lcx_a') == before


async def test_control_cancel_in_teardown_still_unloads(bot, ext, gates):
    gates.hold = {'teardown'}
    ext('lcx_a.py', TWO_COGS.format(version=1))
    await bot.load_extension('lcx_a')
    task = asyncio.create_task(bot.unload_extension('lcx_a'))
    await gates.until('teardown')
    await cancel(task)
    assert task.cancelled()
    assert leftovers(bot, 'lcx_a') == {}


# ---- cancellation


async def test_CancelLoad(bot, ext, gates):
    gates.hold = {'load'}
    ext('lcx_a.py', TWO_COGS.format(version=1))
    task = asyncio.create_task(bot.load_extension('lcx_a'))
    await gates.until('one.load')
    gates.release('one.load')
    await gates.until('two.load')
    await cancel(task)
    assert task.cancelled()
    assert leftovers(bot, 'lcx_a') == {}


async def test_CancelUnload(bot, ext, gates):
    gates.hold = {'unload'}
    ext('lcx_a.py', TWO_COGS.format(version=1))
    await bot.load_extension('lcx_a')
    task = asyncio.create_task(bot.unload_extension('lcx_a'))
    await gates.until('one.unload')
    await cancel(task)
    assert task.cancelled()
    assert leftovers(bot, 'lcx_a') == {}


@pytest.mark.parametrize(
    'where',
    [
        pytest.param('one.load', id='CancelLoad'),
        pytest.param('one.unload', id='CancelUnload'),
        pytest.param('teardown', id='control'),
    ],
)
async def test_cancelled_reload(bot, ext, gates, where):
    """A cancelled reload unloads the extension. In teardown it does so today, elsewhere parts of it stay."""
    gates.hold = set()
    ext('lcx_a.py', TWO_COGS.format(version=1))
    await bot.load_extension('lcx_a')
    gates.hold = {where.rpartition('.')[2]}
    task = asyncio.create_task(bot.reload_extension('lcx_a'))
    await gates.until(where)
    gates.hold = set()
    await cancel(task)
    assert task.cancelled()
    assert leftovers(bot, 'lcx_a') == {}


async def test_SwallowedCancel(bot, gates):
    @bot.command()
    async def taken(ctx): ...

    class Loses(commands.Cog):
        async def cog_unload(self):
            await gates.wait('undo')

        @commands.command()
        async def taken(self, ctx): ...

    task = asyncio.create_task(bot.add_cog(Loses()))
    await gates.until('undo')
    await cancel(task)
    assert task.cancelled(), repr(task.exception())


# ---- a failed reload


async def test_RollbackLeavesRemnants(bot, ext, gates):
    gates.fail.clear()
    ext(
        'lcx_a.py',
        """
        class One(commands.Cog): pass
        async def setup(bot):
            await bot.add_cog(One())
            if gates.fail: raise RuntimeError('database is down')
        """,
    )
    await bot.load_extension('lcx_a')
    gates.fail.add('setup')  # both the new and the old setup now fail
    assert await outcome(bot.reload_extension('lcx_a')) != 'ok'
    assert leftovers(bot, 'lcx_a') == {}


async def test_RollbackImportsNewCode(bot, ext, gates):
    ext('lcx_p/__init__.py', 'async def setup(bot):\n    from .core import Core\n    await bot.add_cog(Core())\n')
    ext('lcx_p/core.py', 'class Core(commands.Cog):\n    version = 1\n')
    await bot.load_extension('lcx_p')
    ext('lcx_p/core.py', 'this is a syntax error')
    result = await outcome(bot.reload_extension('lcx_p'))
    assert 'lcx_p' in bot.extensions, result
    assert bot.cogs['Core'].version == 1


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


def names(bot):
    text = [command.qualified_name for command in bot.walk_commands()]
    return sorted(text), sorted(command.qualified_name for command in bot.tree.walk_commands())


@pytest.mark.parametrize('source', [pytest.param(GROUPS, id='decorators'), pytest.param(FILLED_GROUPS, id='control_setup')])
async def test_GroupEmptied(bot, ext, gates, source):
    """The unload empties the groups of the module, and the roll-back adds them again without the subcommands
    that decorators had added. If setup adds the subcommands, it does so again in the roll-back."""
    ext('lcx_a.py', source)
    await bot.load_extension('lcx_a')
    before = names(bot)
    assert before == (['admin', 'admin ban', 'mixed', 'mixed sub'], ['mixed', 'mixed sub'])
    ext('lcx_a.py', source + 'raise RuntimeError\n')
    assert await outcome(bot.reload_extension('lcx_a')) == 'ExtensionFailed'
    assert names(bot) == before


async def test_FailedLoadKeepsSubmodules(bot, ext, gates):
    ext('lcx_p/__init__.py', 'from . import good, bad\nVALUE = good.VALUE\nasync def setup(bot): pass\n')
    ext('lcx_p/good.py', 'VALUE = 1\n')
    ext('lcx_p/bad.py', 'raise RuntimeError\n')
    assert await outcome(bot.load_extension('lcx_p')) == 'ExtensionFailed'
    left = leftovers(bot, 'lcx_p')
    ext('lcx_p/good.py', 'VALUE = 2\n')
    ext('lcx_p/bad.py', '')
    await bot.load_extension('lcx_p')
    assert (left, bot.extensions['lcx_p'].VALUE) == ({}, 2)


# ---- overlapping operations


async def test_OverlapSameName_double_load(bot, ext, gates):
    """The second load fails, and its clean-up deletes what the first one registered."""
    gates.hold = {'load'}
    ext('lcx_a.py', TWO_COGS.format(version=1))
    first = asyncio.create_task(bot.load_extension('lcx_a'))
    await gates.until('one.load')
    second = asyncio.create_task(bot.load_extension('lcx_a'))
    await asyncio.sleep(0)
    gates.release('one.load')
    await gates.until('two.load')
    gates.release('two.load')
    results = [await outcome(first), await outcome(second)]
    # the call that said it succeeded must have left a loaded extension
    assert (sorted(bot.cogs), list(bot.extensions)) == (['One', 'Two'], ['lcx_a'])
    assert sorted(results) == ['ExtensionAlreadyLoaded', 'ok']


async def test_OverlapSameName_double_reload(bot, ext, gates):
    """The first reload succeeds with version 2; the second one then fails and brings version 1 back."""
    gates.hold = set()
    ext('lcx_a.py', TWO_COGS.format(version=1))
    await bot.load_extension('lcx_a')
    before = leftovers(bot, 'lcx_a')
    ext('lcx_a.py', TWO_COGS.format(version=2))
    gates.hold = {'unload'}
    first = asyncio.create_task(bot.reload_extension('lcx_a'))
    await gates.until('one.unload')
    gates.hold = {'teardown'}
    second = asyncio.create_task(bot.reload_extension('lcx_a'))
    await asyncio.sleep(0)
    gates.hold = set()
    gates.release('one.unload')
    first_result = await outcome(first)
    gates.release('teardown')
    second_result = await outcome(second)
    assert first_result == 'ok'
    assert bot.extensions['lcx_a'].VERSION == 2
    assert leftovers(bot, 'lcx_a') == before
    assert second_result == 'ExtensionNotLoaded'


async def test_OverlapSameName_double_unload(bot, ext, gates):
    """The second unload outlives the first and strips a fresh load of its record."""
    gates.hold = {'teardown'}
    ext('lcx_a.py', TWO_COGS.format(version=1))
    await bot.load_extension('lcx_a')
    before = leftovers(bot, 'lcx_a')
    first = asyncio.create_task(bot.unload_extension('lcx_a'))
    await gates.until('teardown')
    gates.open['teardown'], late = asyncio.Event(), gates.open['teardown']
    second = asyncio.create_task(bot.unload_extension('lcx_a'))
    await asyncio.sleep(0)
    late.set()
    await first
    await bot.load_extension('lcx_a')
    gates.release('teardown')
    second_result = await outcome(second)
    assert leftovers(bot, 'lcx_a') == before
    assert second_result == 'ExtensionNotLoaded'


async def test_AddCogRace(bot, gates):
    """Two add_cog calls with the same cog name both succeed; the loser can never be removed."""

    class Same(commands.Cog):
        def __init__(self, label):
            self.label = label

        async def cog_load(self):
            await gates.wait('load')

        async def cog_unload(self):
            gates.log.append(f'unload {self.label}')

        async def bot_check(self, ctx):
            return False

        @commands.Cog.listener()
        async def on_x(self): ...

    tasks = [asyncio.create_task(bot.add_cog(Same(i))) for i in (1, 2)]
    await gates.until('load')
    await asyncio.sleep(0)
    gates.release('load')
    results = sorted([await outcome(t) for t in tasks])
    await bot.remove_cog('Same')
    assert leftovers(bot) == {}
    assert results == ['ClientException', 'ok']


async def test_StaleSnapshot(bot, ext, gates):
    """While A unloads, B replaces A's second cog. A's unload then removes B's cog."""
    gates.hold = {'unload'}
    ext('lcx_a.py', TWO_COGS.format(version=1))
    ext(
        'lcx_b.py',
        """
        class Two(commands.Cog): pass
        async def setup(bot): await bot.add_cog(Two(), override=True)
        """,
    )
    await bot.load_extension('lcx_a')
    unload = asyncio.create_task(bot.unload_extension('lcx_a'))
    await gates.until('one.unload')
    await bot.load_extension('lcx_b')
    gates.release('one.unload')
    await unload
    assert list(bot.extensions) == ['lcx_b']
    assert list(bot.cogs) == ['Two']


async def test_NestedExtension(bot, ext, gates):
    """Unloading lcx_p strips the separately loaded lcx_p.child but leaves it listed as loaded."""
    ext('lcx_p/__init__.py', 'async def setup(bot): pass\n')
    ext('lcx_p/child.py', 'class Child(commands.Cog): pass\nasync def setup(bot): await bot.add_cog(Child())\n')
    await bot.load_extension('lcx_p')
    await bot.load_extension('lcx_p.child')
    await bot.unload_extension('lcx_p')
    assert ('lcx_p.child' in bot.extensions) == ('Child' in bot.cogs)


# ---- adding and removing one cog


async def test_GroupLeak(bot, gates):
    class G(commands.GroupCog, name='g'):
        fail = True

        async def cog_load(self):
            if self.fail:
                raise RuntimeError

        @app_commands.command()
        async def sub(self, interaction): ...

    assert await outcome(bot.add_cog(G())) == 'RuntimeError'
    left = leftovers(bot)
    G.fail = False
    assert (left, await outcome(bot.add_cog(G()))) == ({}, 'ok')


@pytest.mark.parametrize('guild', [False, True])
async def test_GroupNotRemoved(bot, gates, guild):
    class MyCog(commands.GroupCog, group_name='my-cog'):
        @app_commands.command()
        async def sub(self, interaction): ...

    if guild:
        MyCog = app_commands.guilds(GUILD)(MyCog)
    await bot.add_cog(MyCog())
    await bot.remove_cog('MyCog')
    assert (leftovers(bot), await outcome(bot.add_cog(MyCog()))) == ({}, 'ok')


async def test_GroupNotRemoved_deletes_other(bot, gates):
    """remove_cog uses the cog's name as if it were the slash command's name."""

    @bot.tree.command()
    async def ban(interaction): ...

    class Moderation(commands.GroupCog, name='ban', group_name='mod'):
        @app_commands.command()
        async def sub(self, interaction): ...

    await bot.add_cog(Moderation())
    await bot.remove_cog('ban')
    assert leftovers(bot) == {'global app commands': ['ban']}


async def test_InjectNoUndo(bot, gates):
    @bot.tree.command()
    async def taken(interaction): ...

    class Loses(commands.Cog):
        async def cog_unload(self):
            gates.log.append('unload')

        async def bot_check(self, ctx):
            return False

        @commands.Cog.listener()
        async def on_x(self): ...

        @commands.command()
        async def text(self, ctx): ...

        @app_commands.command()
        async def taken(self, interaction): ...

    assert await outcome(bot.add_cog(Loses())) == 'CommandAlreadyRegistered'
    assert (leftovers(bot), gates.log) == ({'global app commands': ['taken']}, ['unload'])


async def test_InjectNoUndo_extension(bot, ext, gates):
    """In an extension the bot-wide check survives the failed load, and here blocks every command."""

    @bot.tree.command()
    async def taken(interaction): ...

    ext(
        'lcx_a.py',
        """
        class Loses(commands.Cog):
            async def bot_check(self, ctx): return False
            @app_commands.command()
            async def taken(self, interaction): pass
        async def setup(bot): await bot.add_cog(Loses())
        """,
    )
    assert await outcome(bot.load_extension('lcx_a')) == 'ExtensionFailed'
    assert leftovers(bot, 'lcx_a') == {'global app commands': ['taken']}


async def test_HybridUndo(bot, gates):
    """The text half of a hybrid command stays when its slash half is a duplicate."""

    @bot.tree.command()
    async def taken(interaction): ...

    class Loses(commands.Cog):
        @commands.hybrid_command()
        async def taken(self, ctx): ...

    assert await outcome(bot.add_cog(Loses())) == 'CommandAlreadyRegistered'
    assert leftovers(bot) == {'global app commands': ['taken']}


async def test_RemoveByName_failed_load(bot, ext, gates):
    """A failed load deletes the slash command it collided with, which belongs to someone else."""

    @bot.tree.command()
    async def taken(interaction): ...

    ext(
        'lcx_a.py',
        """
        class Loses(commands.Cog):
            @commands.hybrid_command()
            async def taken(self, ctx): pass
        async def setup(bot): await bot.add_cog(Loses())
        """,
    )
    assert await outcome(bot.load_extension('lcx_a')) == 'ExtensionFailed'
    assert bot.tree.get_command('taken') is taken


async def test_RemoveByName_alias(bot, gates):
    @bot.tree.command()
    async def taken(interaction): ...

    @bot.command()
    async def short(ctx): ...

    class Loses(commands.Cog):
        @commands.hybrid_command(aliases=['short'])
        async def taken(self, ctx): ...

    assert await outcome(bot.add_cog(Loses())) == 'CommandRegistrationError'
    assert bot.tree.get_command('taken') is taken


async def test_StickyGuild(bot, gates):
    class Mixed(commands.Cog):
        @app_commands.command()
        @app_commands.guilds(GUILD)
        async def local(self, interaction): ...

        @app_commands.command()
        async def everywhere(self, interaction): ...

    await bot.add_cog(Mixed())
    await bot.remove_cog('Mixed')
    assert leftovers(bot) == {}


@pytest.mark.parametrize('method', ['add_cog', 'remove_cog'])
async def test_GuildArguments(bot, gates, method):
    """guild and guilds exclude each other. The call raises, but only after it changed something."""

    class Both(commands.Cog):
        async def bot_check(self, ctx):
            return True

        @commands.Cog.listener()
        async def on_x(self): ...

        @app_commands.command()
        async def slash(self, interaction): ...

    cog = Both()
    if method == 'remove_cog':
        await bot.add_cog(cog)
    before = leftovers(bot)
    argument = cog if method == 'add_cog' else 'Both'
    assert await outcome(getattr(bot, method)(argument, guild=GUILD, guilds=[GUILD])) == 'TypeError'
    assert leftovers(bot) == before
