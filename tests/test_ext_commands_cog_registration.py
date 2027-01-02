"""Adding cogs and commands to a bot, and removing them again: all of it, and nothing that belongs to others."""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace

import pytest

import discord
from discord import app_commands
from discord.ext import commands

from extension_files import (  # noqa: F401
    GUILD,
    bot,
    cancel,
    ext,
    finish,
    gates,
    make_bot,
    names,
    outcome,
    registered,
    slash_command,
)
from fakes.clock import settle, wall
from limits_application import BOT, Application, World

pytestmark = pytest.mark.asyncio


@commands.command(name='taken')
async def text_command(ctx): ...


# ---- commands and slash commands with the same names


async def test_failed_extension_keeps_the_slash_command_of_others(bot, ext, gates):
    taken = slash_command('taken')
    bot.tree.add_command(taken)
    ext(
        'ext_a.py',
        """
        class Loses(commands.Cog):
            @commands.hybrid_command()
            async def taken(self, ctx): pass
        async def setup(bot): await bot.add_cog(Loses())
        """,
    )
    assert await outcome(bot.load_extension('ext_a')) == 'ExtensionFailed'
    assert bot.tree.get_command('taken') is taken
    assert registered(bot, 'ext_a') == {'global slash commands': ['taken']}


async def test_failed_alias_keeps_the_slash_command_of_others(bot):
    taken = slash_command('one')
    bot.tree.add_command(taken)
    bot.add_command(text_command)

    @commands.hybrid_command(name='one', aliases=['taken'])
    async def loses(ctx): ...

    with pytest.raises(commands.CommandRegistrationError):
        bot.add_command(loses)
    assert bot.tree.get_command('one') is taken
    assert registered(bot) == {'commands': ['taken'], 'global slash commands': ['one']}


async def test_removing_a_cog_keeps_the_command_that_overrode_its_own(bot):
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


async def test_removing_an_alias_keeps_the_slash_commands(bot):
    @bot.hybrid_command(aliases=['short'])
    async def long(ctx): ...

    short = slash_command('short')
    bot.tree.add_command(short)
    hybrid = bot.get_command('long')
    assert bot.remove_command('short') is hybrid
    assert bot.tree.get_command('short') is short
    assert bot.get_command('long') is hybrid
    assert bot.tree.get_command('long') is hybrid.app_command


async def test_removing_a_command_keeps_what_was_put_into_a_guild_by_hand(bot):
    """Only the guilds of the command itself count."""
    _, remove = await add_hybrids(bot, 'command')
    bot.tree.copy_global_to(guild=GUILD)
    await remove()
    assert registered(bot) == {'guild slash commands': ['many', 'one']}


async def test_slash_half_that_the_user_made_is_removed(bot):
    @commands.hybrid_command()
    async def one(ctx): ...

    one.app_command = slash_command('one')
    bot.add_command(one)
    bot.remove_command('one')
    assert registered(bot) == {}


# ---- Command.update, which can take the slash half away from a hybrid command while the command tree keeps it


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
    """Add new hybrid commands. Returns them, and a coroutine function that removes them all."""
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
async def test_removal_after_update(bot, how, updates):
    updated, remove = await add_hybrids(bot, how)
    before = registered(bot)
    assert (before['global slash commands'], before['guild slash commands']) == (['many', 'one'], ['local'])
    for _ in range(updates):
        for command in updated:
            command.update(help='new')
    for alias in 'oml':
        bot.remove_command(alias)
    assert registered(bot) == {**before, 'commands': sorted(HYBRIDS)}
    await remove()
    assert registered(bot) == {}
    await add_hybrids(bot, how)
    assert registered(bot) == before


@pytest.mark.parametrize('how', ['command', 'cog'])
async def test_removal_after_update_without_a_slash_half(bot, how):
    """The command has none any more, but the one from before is still in the tree."""
    updated, remove = await add_hybrids(bot, how)
    for command in updated:
        command.update(with_app_command=False)
    assert not any(command.app_command for command in updated)
    await remove()
    assert registered(bot) == {}


@pytest.mark.parametrize('how', ['command', 'cog'])
async def test_removal_after_update_keeps_the_slash_commands_of_others(bot, how):
    """Somebody replaced the slash halves by commands of their own."""
    updated, remove = await add_hybrids(bot, how)
    foreign = {}
    for command in updated:
        command.update(help='new')
        foreign[command.name] = slash_command(command.name)
        bot.tree.add_command(foreign[command.name], guild=GUILD if command.name == 'local' else None, override=True)
    await remove()
    assert registered(bot) == {'global slash commands': ['many', 'one'], 'guild slash commands': ['local']}
    for name, command in foreign.items():
        assert bot.tree.get_command(name, guild=GUILD if name == 'local' else None) is command


@pytest.mark.parametrize('how', ['command', 'cog'])
async def test_removal_after_the_new_slash_half_was_registered(bot, how):
    """Each time it is turned off and on, the command gets another slash half. The tree has the second of three."""
    updated, remove = await add_hybrids(bot, how)
    for command in updated:
        guild = GUILD if command.name == 'local' else None
        halves = [bot.tree.get_command(command.name, guild=guild)]
        for _ in range(2):
            command.update(with_app_command=False)
            command.update(with_app_command=True)
            halves.append(command.app_command)
        assert len(set(map(id, halves))) == 3
        bot.tree.add_command(halves[1], guild=guild, override=True)
    await remove()
    assert registered(bot) == {}


@pytest.mark.parametrize('changes', [{'name': 'new'}, {'name': 'new', 'aliases': ['one']}, {'aliases': ['x']}])
async def test_removal_by_the_registered_name(bot, changes):
    """The bot keeps the names that a command had when it was added."""
    (command, *_), _ = await add_hybrids(bot, 'command')
    command.update(**changes)
    if changes.get('aliases') != ['one']:
        bot.remove_command('o')
        assert bot.get_command('one') is command and bot.tree.get_command('one')
    bot.remove_command('one')
    assert bot.get_command('one') is None and bot.tree.get_command('one') is None


async def test_removal_by_the_registered_name_removes_old_aliases(bot):
    (command, *_), _ = await add_hybrids(bot, 'command')
    command.update(aliases=[])
    bot.remove_command('one')
    assert bot.get_command('o') is None and bot.tree.get_command('one') is None


async def test_removal_from_a_case_insensitive_bot():
    bot = make_bot(case_insensitive=True)
    await add_hybrids(bot, 'command')
    bot.remove_command('ONE')
    assert bot.get_command('one') is None and bot.tree.get_command('one') is None


@pytest.mark.parametrize('how', ['remove_cog', 'fails', 'unload', 'reload'])
async def test_renamed_commands_are_removed(bot, ext, gates, how):
    """The names of the commands changed after they were added, so only the objects tell who owns what."""
    ext(
        'ext_a.py',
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
        # the slash command of the cog is taken, and its other commands are renamed before that is noticed
        add_command = bot.tree.add_command

        def rename_and_fail(command, **kwargs):
            if command.name == 'slash':
                for name in ('one', 'many', 'plain'):
                    bot.get_command(name).update(name=f'new-{name}', aliases=[])
                raise app_commands.CommandAlreadyRegistered('slash', None)
            add_command(command, **kwargs)

        bot.tree.add_command = rename_and_fail
        assert await outcome(bot.load_extension('ext_a')) == 'ExtensionFailed'
        assert registered(bot, 'ext_a') == {}
        return
    await bot.load_extension('ext_a')
    before = registered(bot, 'ext_a')
    for name in ('one', 'many', 'plain', 'top'):
        bot.get_command(name).update(name=f'new-{name}', aliases=[])

    @bot.command(name='new-plain')
    async def foreign(ctx): ...

    if how == 'remove_cog':
        await bot.remove_cog('Names')
        assert registered(bot)['commands'] == ['new-plain', 't', 'top']
        assert registered(bot)['global slash commands'] == ['top']
    elif how == 'unload':
        await bot.unload_extension('ext_a')
        assert registered(bot, 'ext_a') == {'commands': ['new-plain']}
    else:
        await bot.reload_extension('ext_a')
        assert registered(bot, 'ext_a') == {**before, 'commands': sorted([*before['commands'], 'new-plain'])}
    assert bot.get_command('new-plain') is foreign


async def test_renamed_group_that_was_added_twice_is_removed_with_its_cog(bot):
    """It is registered under both names then, as text and as a slash command."""

    class Many(commands.Cog):
        @commands.hybrid_group(guild_ids=[GUILD.id])
        async def many(self, ctx): ...

        @many.command()
        async def leaf(self, ctx): ...

    cog = Many()
    await bot.add_cog(cog)
    before = registered(bot)
    cog.many.update(name='new')
    bot.add_command(cog.many)
    assert registered(bot) == {**before, 'commands': ['many', 'new'], 'guild slash commands': ['many', 'new']}
    await bot.remove_cog('Many')
    assert registered(bot) == {}
    await bot.add_cog(Many())
    assert registered(bot) == before


async def test_update_of_subcommands(bot):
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
    assert registered(bot) == {}


@pytest.mark.parametrize('attrs', [{}, {'command_attrs': {'hidden': True}}])
async def test_slash_halves_belong_to_the_commands_of_their_cog_instance(attrs):
    """Each instance of a cog has copies of its commands."""

    class Nested(commands.Cog, **attrs):
        @commands.hybrid_command()
        async def top(self, ctx): ...

        @commands.hybrid_group()
        async def outer(self, ctx): ...

        @outer.group()
        async def inner(self, ctx): ...

        @inner.command()
        async def deep(self, ctx): ...

    for cog in (Nested(), Nested()):
        for command in (cog.top, cog.outer, cog.inner, cog.deep):
            assert command.app_command.wrapped is command


# ---- many commands


def make_large_cog():
    """A cog with ten hybrid commands."""
    body = {}
    for number in range(10):

        @commands.hybrid_command(name=f'hybrid{number}', aliases=[f'h{number}'])
        async def callback(self, ctx): ...

        body[f'hybrid{number}'] = callback
    return type('Large', (commands.Cog,), body)()


async def test_removing_a_cog_looks_through_the_command_tree_once(bot, monkeypatch):
    """A tree can have commands for thousands of guilds."""
    looked = []
    find = bot.tree._find_hybrids
    monkeypatch.setattr(bot.tree, '_find_hybrids', lambda commands: looked.append(None) or find(commands))
    await bot.add_cog(make_large_cog())
    await bot.remove_cog('Large')
    assert (registered(bot), len(looked)) == ({}, 1)


async def test_remove_command_can_be_overridden():
    """It is called for each command of a cog, and may change the command tree meanwhile."""
    own = slash_command('hybrid5')
    removed = []

    class Bot(commands.Bot):
        def remove_command(self, name, /):
            if not removed:
                self.tree.add_command(own, override=True)
            removed.append(name)
            return super().remove_command(name)

    bot = make_bot(Bot)
    await bot.add_cog(make_large_cog())
    await bot.remove_cog('Large')
    assert removed == [f'hybrid{number}' for number in range(10)]
    assert registered(bot) == {'global slash commands': ['hybrid5']}
    assert bot.tree.get_command('hybrid5') is own


# ---- the guilds of slash commands


async def test_removing_a_cog_with_commands_for_different_guilds(bot):
    class Mixed(commands.Cog):
        @app_commands.command()
        @app_commands.guilds(GUILD)
        async def local(self, interaction): ...

        @app_commands.command()
        async def everywhere(self, interaction): ...

    await bot.add_cog(Mixed())
    await bot.remove_cog('Mixed')
    assert registered(bot) == {}


async def test_remove_cog_needs_the_guild_that_add_cog_got(bot):
    """The documentation says that it removes the global command otherwise."""

    class Plain(commands.Cog):
        @app_commands.command()
        async def slash(self, interaction): ...

    await bot.add_cog(Plain(), guild=GUILD)
    await bot.remove_cog('Plain')
    assert registered(bot) == {'guild slash commands': ['slash']}


# ---- a cog that can't be added


class Loses(commands.Cog):
    """The name of its slash command is taken."""

    def __init__(self, gates):
        self.gates = gates

    async def cog_unload(self):
        self.gates.log.append('unload')

    async def bot_check(self, ctx):
        return False

    @commands.Cog.listener()
    async def on_x(self): ...

    @commands.command()
    async def text(self, ctx): ...

    @app_commands.command()
    async def taken(self, interaction): ...


async def test_cog_with_a_taken_slash_command_leaves_nothing(bot, gates):
    bot.tree.add_command(slash_command('taken'))
    assert await outcome(bot.add_cog(Loses(gates))) == 'CommandAlreadyRegistered'
    assert (registered(bot), gates.log) == ({'global slash commands': ['taken']}, ['unload'])


async def test_extension_with_a_taken_slash_command_leaves_nothing(bot, ext):
    """A check that stays would block every command of the bot."""
    bot.tree.add_command(slash_command('taken'))
    ext(
        'ext_a.py',
        """
        class Loses(commands.Cog):
            async def bot_check(self, ctx): return False
            @app_commands.command()
            async def taken(self, interaction): pass
        async def setup(bot): await bot.add_cog(Loses())
        """,
    )
    assert await outcome(bot.load_extension('ext_a')) == 'ExtensionFailed'
    assert registered(bot, 'ext_a') == {'global slash commands': ['taken']}


@pytest.mark.parametrize('how', ['command', 'cog'])
async def test_hybrid_command_with_a_taken_slash_command_leaves_nothing(bot, how):
    taken = slash_command('one')
    bot.tree.add_command(taken)
    with pytest.raises(app_commands.CommandAlreadyRegistered):
        await add_hybrids(bot, how)
    assert registered(bot) == {'global slash commands': ['one']}
    assert bot.tree.get_command('one') is taken


async def test_hooks_without_async(bot, gates):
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
    bot.add_command(text_command)
    assert await outcome(bot.add_cog(Sync())) == 'CommandRegistrationError'
    assert gates.log == ['load', 'unload'] * 2
    assert registered(bot) == {'commands': ['taken']}


async def test_cog_that_was_overridden_does_not_come_back(bot, gates):
    class Same(commands.Cog):
        async def cog_load(self):
            if gates.fail:
                raise RuntimeError

    await bot.add_cog(Same())
    gates.fail.add('load')
    assert await outcome(bot.add_cog(Same(), override=True)) == 'RuntimeError'
    assert registered(bot) == {}


# ---- the slash group of a GroupCog


class Group(commands.GroupCog, name='name', group_name='group'):
    def __init__(self, gates):
        self.gates = gates

    async def cog_load(self):
        if 'load' in self.gates.hold:
            await self.gates.wait('load')
        if 'load' in self.gates.fail:
            raise RuntimeError

    async def cog_unload(self):
        self.gates.log.append('unload')

    @app_commands.command()
    async def sub(self, interaction): ...

    @commands.command()
    async def taken(self, ctx): ...


async def test_group_cog_whose_cog_load_fails_leaves_no_group(bot, gates):
    gates.fail.add('load')
    assert await outcome(bot.add_cog(Group(gates))) == 'RuntimeError'
    assert registered(bot) == {}
    gates.fail.clear()
    await bot.add_cog(Group(gates))
    assert gates.log == []


async def test_group_cog_whose_cog_load_is_cancelled_leaves_no_group(bot, gates):
    gates.hold.add('load')
    task = await gates.start(bot.add_cog(Group(gates)))
    await cancel(task)
    # cog_load did not finish, so there is nothing for cog_unload to undo
    assert (registered(bot), gates.log) == ({}, ['load'])


async def test_group_cog_with_a_taken_text_command_leaves_no_group(bot, gates):
    bot.add_command(text_command)
    assert await outcome(bot.add_cog(Group(gates))) == 'CommandRegistrationError'
    assert (registered(bot), gates.log) == ({'commands': ['taken']}, ['unload'])


@pytest.mark.parametrize('guild', [False, True])
async def test_removing_a_group_cog(bot, guild):
    class MyCog(commands.GroupCog, group_name='my-cog'):
        @app_commands.command()
        async def sub(self, interaction): ...

    if guild:
        MyCog = app_commands.guilds(GUILD)(MyCog)
    await bot.add_cog(MyCog())
    await bot.remove_cog('MyCog')
    assert registered(bot) == {}
    await bot.add_cog(MyCog())


async def test_removing_a_group_cog_keeps_the_slash_command_with_the_name_of_the_cog(bot, gates):
    name = slash_command('name')
    bot.tree.add_command(name)
    await bot.add_cog(Group(gates))
    await bot.remove_cog('name')
    assert registered(bot) == {'global slash commands': ['name']}
    assert bot.tree.get_command('name') is name


async def test_group_cog_with_hybrid_commands(bot):
    class Mixed(commands.GroupCog, group_name='mixed'):
        @commands.hybrid_command(aliases=['h'])
        async def hybrid(self, ctx): ...

        @commands.hybrid_group()
        async def nested(self, ctx): ...

        @nested.command()
        async def inner(self, ctx): ...

    await bot.add_cog(Mixed())
    before = {'cogs': ['Mixed'], 'commands': ['h', 'hybrid', 'nested'], 'global slash commands': ['mixed']}
    assert registered(bot) == before
    # Here the slash halves belong to the group of the cog, which stays until the cog is removed
    bot.get_command('hybrid').update(help='new')
    bot.remove_command('hybrid')
    assert bot.tree.get_command('mixed').get_command('hybrid')
    await bot.remove_cog('Mixed')
    assert registered(bot) == {}


# ---- a slash use of a subcommand in a hybrid group of a cog


once = app_commands.checks.cooldown(1, 60)
DURING = {
    'never': lambda cog: None,
    'off': lambda cog: cog.child.update(with_app_command=False),
    'off and on': lambda cog: (cog.child.update(with_app_command=False), cog.child.update(with_app_command=True)),
    'updated': lambda cog: cog.child.update(help='new'),
}


def make_jobs(base, **kwargs):
    """A cog that writes down what it is asked and told, and its number. It refuses what it is told to refuse."""

    class Jobs(base, **kwargs):
        def __init__(self, number=1, refuse=None, in_init=None, in_load=None):
            self.number, self.refuse, self.in_load, self.log = number, refuse, in_load, []
            if in_init:
                in_init(self)

        async def cog_load(self):
            if self.in_load:
                self.in_load(self)

        def ask(self, what):
            self.log.append(what)
            return self.refuse != what

        async def interaction_check(self, interaction):
            return self.ask('interaction_check')

        async def cog_check(self, ctx):
            return self.ask('cog_check')

        async def cog_before_invoke(self, ctx):
            self.ask('before')

        async def cog_after_invoke(self, ctx):
            self.ask('after')

        async def cog_command_error(self, ctx, error):
            self.ask(type(error).__name__)

        @commands.hybrid_group(fallback='show')
        async def parent(self, ctx): ...

        @parent.command()
        @once
        async def child(self, ctx, word: str):
            assert ctx.cog is self
            if not self.ask('callback'):
                raise RuntimeError

        @child.autocomplete('word')
        async def complete(self, interaction, current):
            self.ask('autocomplete')
            return []

        @child.error
        async def on_child_error(self, ctx, error):
            self.ask('on_error')

    return Jobs


def slash_half(bot, cog, name='child'):
    """What Discord's users reach."""
    group = cog.__cog_app_commands_group__
    return (bot.tree.get_command(group.name) if group else bot.tree).get_command('parent').get_command(name)


@contextlib.asynccontextmanager
async def jobs_application(*cogs):
    """Bots that Discord knows, one for each cog. Each app has its cog, and the errors that no handler of it got."""
    world = World()
    apps = []
    with wall(world.local):
        async with contextlib.AsyncExitStack() as stack:
            for number, cog in enumerate(cogs):
                bot = commands.Bot(**BOT)
                app = Application(bot, 900 + number, world)
                app.cog, app.lost = cog, []

                async def on_error(interaction, error, app=app):
                    app.lost.append(error)

                bot.tree.on_error = on_error
                await stack.enter_async_context(app.connected(memory=True))
                await bot.add_cog(cog)
                app.register()
                apps.append(app)
            yield apps


async def use_child(app, user=1, **kwargs):
    app.cog.log.clear()
    group = app.cog.__cog_app_commands_group__
    app.slash(f'{group.name} parent child' if group else 'parent child', user, word='x', **kwargs)
    await settle()
    assert app.lost == []
    return app.cog.log


@pytest.mark.parametrize('change', DURING)
@pytest.mark.parametrize('when', ['in_init', 'in_load'])
@pytest.mark.parametrize('base', [commands.Cog, commands.GroupCog])
async def test_slash_use_of_a_subcommand_runs_with_its_cog(base, when, change):
    """Its checks are asked, its callback gets it, and its error handlers are called. So is autocomplete."""
    checks = ['interaction_check', 'cog_check']
    expected = {
        None: [*checks, 'before', 'callback', 'after'],
        'interaction_check': [*checks[:1], 'on_error', 'CheckFailure'],
        'cog_check': [*checks, 'on_error', 'CheckFailure'],
        'callback': [*checks, 'before', 'callback', 'after', 'on_error', 'HybridCommandError'],
    }
    async with jobs_application(make_jobs(base)(**{when: DURING[change]})) as (app,):
        for user, (refuse, log) in enumerate(expected.items(), 1):
            app.cog.refuse = refuse
            assert await use_child(app, user) == log
        app.cog.log.clear()
        interaction = SimpleNamespace(response=SimpleNamespace(is_done=lambda: True))
        await slash_half(app.bot, app.cog)._invoke_autocomplete(interaction, 'word', SimpleNamespace(word='x'))
        assert app.cog.log == ['autocomplete']


@pytest.mark.parametrize('change', DURING)
@pytest.mark.parametrize('base', [commands.Cog, commands.GroupCog])
async def test_slash_cooldown_of_a_subcommand_belongs_to_the_cog_instance(base, change):
    Jobs = make_jobs(base)
    async with jobs_application(Jobs(1, in_init=DURING[change]), Jobs(2, in_init=DURING[change])) as apps:
        for app in apps:
            assert 'callback' in await use_child(app)
            assert 'callback' not in await use_child(app)
        assert 'callback' in await use_child(apps[0], at=60)


@pytest.mark.parametrize(
    'names',
    [{}, {'name': 'parent'}, {'group_name': 'parent'}, {'name': 'x', 'group_name': app_commands.locale_str('parent-child')}],
)
async def test_group_cog_has_its_slash_subcommands_before_it_is_added(bot, names):
    """Whatever the names are. Two instances have nothing in common."""
    Jobs = make_jobs(commands.GroupCog, **names)
    cogs = Jobs(), Jobs()
    for cog in cogs:
        group = cog.__cog_app_commands_group__.get_command('parent')
        assert group is cog.parent.app_command and [child.name for child in group.commands] == ['show', 'child']
        for child, command in zip(group.commands, (cog.parent, cog.child)):
            assert child.binding is cog and child.wrapped is command and child.parent is group
            assert child._cooldowns is cog.__discord_app_commands_cooldowns__
        assert group.get_command('child') is cog.child.app_command
    assert cogs[0].child.app_command is not cogs[1].child.app_command
    for _ in range(2):  # also if the same one is added again
        await bot.add_cog(cogs[0])
        assert slash_half(bot, cogs[0]) is cogs[0].child.app_command
        await bot.remove_cog(cogs[0].qualified_name)


@pytest.mark.parametrize('added', [False, True])
@pytest.mark.parametrize('base', [commands.Cog, commands.GroupCog])
async def test_copy_of_a_subcommand_has_the_cog_and_leaves_the_original_alone(bot, base, added):
    cog = make_jobs(base)()
    if added:
        await bot.add_cog(cog)
    half = cog.child.app_command
    for copy in (half.copy(), cog.child.copy().app_command):
        assert copy is not half and copy.binding is cog
        assert copy._cooldowns is cog.__discord_app_commands_cooldowns__
    assert cog.child.app_command is half and half.binding is cog and half.wrapped is cog.child


# ---- a cog class that replaces a hybrid group or a subcommand of its base class


def make_tasks(base):
    """A cog that writes down which function runs, and classes that replace a part of it.

    Each comes with its slash commands, and with the description that each should have.
    """
    nested = base is commands.Cog  # in a GroupCog, a group in a group would be too deep

    class Tasks(base, name='tasks'):
        def __init__(self):
            self.log = []

        async def cog_check(self, ctx):
            self.log.append('check')
            return True

        def ran(self, ctx, what):
            assert ctx.cog is self
            self.log.append(what)

        @commands.hybrid_group(fallback='show', description='old')
        async def outer(self, ctx):
            self.ran(ctx, 'old outer')

        @outer.command(description='old')
        async def child(self, ctx):
            self.ran(ctx, 'old child')

        @outer.command(description='old')
        async def other(self, ctx):
            self.ran(ctx, 'old other')

        if nested:

            @outer.group(fallback='show', description='old')
            async def inner(self, ctx):
                self.ran(ctx, 'old inner')

            @inner.command(description='old')
            async def leaf(self, ctx):
                self.ran(ctx, 'old leaf')

    class Outer(Tasks, name='tasks'):
        @commands.hybrid_group(fallback='show', description='new')
        async def outer(self, ctx):
            self.ran(ctx, 'new outer')

    class OuterTwice(Outer, name='tasks'):
        @commands.hybrid_group(fallback='show', description='newer')
        async def outer(self, ctx):
            self.ran(ctx, 'newer outer')

    class BelowOuter(Outer, name='tasks'): ...

    class OuterAndChild(Tasks, name='tasks'):
        @commands.hybrid_group(fallback='show', description='new')
        async def outer(self, ctx):
            self.ran(ctx, 'new outer')

        @outer.command(description='new')
        async def child(self, ctx):
            self.ran(ctx, 'new child')

    class OuterWithoutChild(Outer, name='tasks'):
        child = None

    class Child(Tasks, name='tasks'):
        @commands.hybrid_command(parent=Tasks.outer, description='new')
        async def child(self, ctx):
            self.ran(ctx, 'new child')

    old = {'outer show': 'old', 'outer child': 'old', 'outer other': 'old'}
    if nested:
        old = {**old, 'outer inner': 'old', 'outer inner show': 'old', 'outer inner leaf': 'old'}
    new = {**old, 'outer show': 'new'}
    classes = {
        'nothing': (Tasks, old),
        'outer': (Outer, new),
        'outer twice': (OuterTwice, {**old, 'outer show': 'newer'}),
        'below outer': (BelowOuter, new),
        'outer and child': (OuterAndChild, {**new, 'outer child': 'new'}),
        'outer without child': (OuterWithoutChild, {name: text for name, text in new.items() if name != 'outer child'}),
        'child': (Child, {**old, 'outer child': 'new'}),
    }
    if not nested:
        return classes

    class OuterAndInner(Tasks, name='tasks'):
        @commands.hybrid_group(fallback='show', description='new')
        async def outer(self, ctx):
            self.ran(ctx, 'new outer')

        @outer.group(fallback='show', description='new')
        async def inner(self, ctx):
            self.ran(ctx, 'new inner')

    class Inner(Tasks, name='tasks'):
        @commands.hybrid_group(parent=Tasks.outer, fallback='show', description='new')
        async def inner(self, ctx):
            self.ran(ctx, 'new inner')

    inner = {'outer inner': 'new', 'outer inner show': 'new'}
    return {**classes, 'outer and inner': (OuterAndInner, {**new, **inner}), 'inner': (Inner, {**old, **inner})}


REPLACED = [(commands.Cog, name) for name in make_tasks(commands.Cog)]
REPLACED += [(commands.GroupCog, name) for name in make_tasks(commands.GroupCog)]
REPLACED = pytest.mark.parametrize(
    'base, replaced', REPLACED, ids=lambda value: value if isinstance(value, str) else value.__name__
)


def slash_descriptions(bot):
    """What sync() tells Discord: the commands below those of the bot, with their descriptions."""

    def walk(option, path):
        for child in option.get('options', ()):
            if child['type'] in (1, 2):
                name = f'{path}{child["name"]}'
                yield name.removeprefix('tasks '), child['description']
                yield from walk(child, f'{name} ')

    (command,) = bot.tree.get_commands()
    found = dict(walk(command.to_dict(bot.tree), f'{command.name} '))
    found.pop('outer', None)  # in a Cog, this is the command of the bot. So its description is that of "outer show"
    return found


@REPLACED
async def test_discord_gets_all_subcommands_of_a_replaced_group_and_their_updates(bot, base, replaced):
    cls, expected = make_tasks(base)[replaced]
    other, cog = cls(), cls()
    await bot.add_cog(cog)
    assert slash_descriptions(bot) == expected
    for command in cog.walk_commands():
        command.update(description=f'update of {command.name}')
    updated = {name: f'update of {name.replace(" show", "").split()[-1]}' for name in expected}
    assert slash_descriptions(bot) == updated
    await bot.remove_cog('tasks')
    await bot.add_cog(other)
    assert slash_descriptions(bot) == expected


@REPLACED
async def test_subcommands_of_a_replaced_group_have_the_slash_half_that_the_bot_gets(bot, base, replaced):
    """From the start, and with the cog. Two instances have nothing in common."""
    cls, expected = make_tasks(base)[replaced]
    cogs = cls(), cls()
    halves = [{command.qualified_name: command.app_command for command in cog.walk_commands()} for cog in cogs]
    assert halves[0].keys() == halves[1].keys() == {name.replace(' show', '') for name in expected}
    assert not set(halves[0].values()) & set(halves[1].values())
    await bot.add_cog(cogs[0])
    sent = {child.qualified_name.removeprefix('tasks '): child for child in bot.tree.walk_commands()}
    for command in cogs[0].walk_commands():
        half = command.app_command
        assert half is halves[0][command.qualified_name] is sent[command.qualified_name]
        assert half.wrapped is command and getattr(cogs[0], command.name) is command
        group = command.parent.app_command if command.parent else cogs[0].__cog_app_commands_group__
        assert half.parent is group
    for cog, names in zip(cogs, halves):
        for half in names.values():
            for child in half.commands if isinstance(half, app_commands.Group) else [half]:
                if not isinstance(child, app_commands.Group):
                    assert child.binding is cog and child.wrapped.cog in (cog, None)
                    assert child._cooldowns is cog.__discord_app_commands_cooldowns__


@REPLACED
async def test_slash_use_runs_the_same_function_as_a_text_use_after_a_replacement(base, replaced):
    cls, expected = make_tasks(base)[replaced]
    async with jobs_application(cls()) as (app,):
        for user, (name, text) in enumerate(expected.items(), 1):
            if name == 'outer inner':
                continue  # only its fallback can be used
            words = name.replace(' show', '')
            for kind, used in (('text', words), ('slash', f'tasks {name}' if base is commands.GroupCog else name)):
                app.cog.log.clear()
                app.invoke(kind, used, user)
                await settle()
                assert (app.cog.log, app.lost) == (['check', f'{text} {words.split()[-1]}'], [])


@pytest.mark.parametrize('base', [commands.Cog, commands.GroupCog])
async def test_replaced_group_with_names_of_inherited_subcommands(bot, base):
    """As a fallback, or for a subcommand that is another attribute. The last one with the name has it, as for text commands."""
    Tasks, expected = make_tasks(base)['nothing']

    class Names(Tasks, name='tasks'):
        @commands.hybrid_group(fallback='other', description='new')
        async def outer(self, ctx): ...

        @outer.command(name='child', description='new')
        async def another(self, ctx): ...

    cog = Names()
    await bot.add_cog(cog)
    del expected['outer show']
    assert slash_descriptions(bot) == {**expected, 'outer child': 'new'}
    group = cog.outer.app_command
    assert group.get_command('other') is cog.other.app_command and cog.other.app_command.wrapped is cog.other
    assert group.get_command('child') is cog.another.app_command and cog.another.app_command.wrapped is cog.another
    cog.child.update(description='of a command that the bot does not have')
    cog.another.update(description='newer')
    assert slash_descriptions(bot) == {**expected, 'outer child': 'newer'}


@pytest.mark.parametrize('replaced', [False, True])
async def test_hybrid_group_that_becomes_a_slash_command_later_has_its_subcommands(bot, replaced):
    """Also those in the group inside of it."""
    Tasks, expected = make_tasks(commands.Cog)['nothing']

    class Off(Tasks, name='tasks'):
        def __init__(self):
            super().__init__()
            if not replaced:
                self.outer.update(with_app_command=False)
            assert not self.outer.app_command
            self.outer.update(with_app_command=True)

        if replaced:

            @commands.hybrid_group(fallback='show', description='old', with_app_command=False)
            async def outer(self, ctx): ...

    cog = Off()
    await bot.add_cog(cog)
    assert slash_descriptions(bot) == expected
    for command in cog.walk_commands():
        command.update(description='new')
    assert slash_descriptions(bot) == dict.fromkeys(expected, 'new')


async def test_attribute_of_two_commands_with_one_function_is_the_last_one():
    """A subcommand can come before a command that isn't in a group."""

    class Shared(commands.Cog):
        async def shared(self, ctx): ...

        @commands.hybrid_group()
        async def outer(self, ctx): ...

        first = outer.command(name='first')(shared)
        second = commands.hybrid_command(name='second')(shared)

    assert Shared().shared.name == 'second'


async def test_slash_half_of_a_command_in_a_text_group_is_not_in_the_group_of_the_cog():
    """Nobody lists it, but the program can add it to the tree."""

    class Mixed(commands.GroupCog):
        @commands.group()
        async def text(self, ctx): ...

        @commands.hybrid_command(parent=text)
        async def sub(self, ctx): ...

    cog = Mixed()
    assert cog.sub.app_command.parent is None and cog.sub.app_command.wrapped is cog.sub
    assert cog.__cog_app_commands_group__.commands == []


async def test_replaced_group_of_a_group_cog_refuses_inherited_groups():
    """As the base class does. Discord would refuse all commands of the bot."""

    class Deep(commands.GroupCog):
        @commands.hybrid_group()
        async def outer(self, ctx): ...

        @outer.group()
        async def inner(self, ctx): ...

    class Replaced(Deep):
        @commands.hybrid_group()
        async def outer(self, ctx): ...

    for cls in (Deep, Replaced):
        with pytest.raises(ValueError, match="'inner' is too nested"):
            cls()


@pytest.mark.parametrize('base', [commands.Cog, commands.GroupCog])
async def test_limit_slash_command_without_a_text_command_in_a_replaced_group(base):
    """It belongs to the slash group of the base class, and so it is gone. This is the same for a slash group that is replaced."""

    class Tasks(base):
        @commands.hybrid_group()
        async def hybrid(self, ctx): ...

        @hybrid.command()
        async def child(self, ctx): ...

        @hybrid.app_command.command()
        async def only(self, interaction): ...

        group = app_commands.Group(name='group', description='old')

        @group.command(name='only')
        async def of_group(self, interaction): ...

    class Replaced(Tasks):
        @commands.hybrid_group()
        async def hybrid(self, ctx): ...

        group = app_commands.Group(name='group', description='new')

    def slash_names(cog):
        groups = cog.hybrid.app_command, next(c for c in cog.__cog_app_commands__ if c.name == 'group')
        return [sorted(command.name for command in group.commands) for group in groups]

    assert slash_names(Tasks()) == [['child', 'only'], ['only']]
    assert slash_names(Replaced()) == [['child'], []]


# ---- two operations at once


async def test_add_cog_is_refused_while_an_override_removes_the_old_cog(bot, gates):
    class Same(commands.Cog):
        async def cog_unload(self):
            if 'unload' in gates.hold:
                await gates.wait('unload')

        @commands.Cog.listener()
        async def on_x(self): ...

    await bot.add_cog(Same())
    gates.hold = {'unload'}
    first = await gates.start(bot.add_cog(Same(), override=True))
    second = await outcome(bot.add_cog(Same()))
    gates.hold = set()
    gates.release('unload')
    assert (await outcome(first), second) == ('ok', 'ClientException')
    await bot.remove_cog('Same')
    assert registered(bot) == {}


async def test_second_add_cog_with_the_same_name_is_refused(bot, gates):
    """If both succeeded, then the checks and listeners of one could never be removed."""

    class Same(commands.Cog):
        async def cog_load(self):
            await gates.wait('load')

        async def bot_check(self, ctx):
            return False

        @commands.Cog.listener()
        async def on_x(self): ...

    first = await gates.start(bot.add_cog(Same()))
    second = await gates.start(bot.add_cog(Same()))
    third = await gates.start(bot.add_cog(Same(), override=True))
    gates.release('load')
    assert [await outcome(task) for task in (first, second, third)] == ['ok', 'ClientException', 'ClientException']
    await bot.remove_cog('Same')
    assert registered(bot) == {}
    await bot.add_cog(Same())


async def test_cancellation_during_the_undo_of_add_cog(bot, gates):
    """The task has to end as cancelled, not with the error of add_cog."""

    class Slow(commands.Cog):
        async def cog_unload(self):
            await gates.wait('unload')

        @commands.command()
        async def taken(self, ctx): ...

    bot.add_command(text_command)
    task = await gates.start(bot.add_cog(Slow()))
    await gates.until('unload')
    await cancel(task)
    assert registered(bot) == {'commands': ['taken']}


# ---- the arguments guild and guilds


@pytest.mark.parametrize('method', ['add_cog', 'remove_cog'])
async def test_guild_together_with_guilds_changes_nothing(bot, method):
    """They exclude each other."""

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
    before = registered(bot)
    argument = cog if method == 'add_cog' else 'Both'
    with pytest.raises(TypeError, match='cannot mix guild and guilds'):
        await getattr(bot, method)(argument, guild=GUILD, guilds=[GUILD])
    assert registered(bot) == before


async def test_add_cog_and_remove_cog_with_the_same_guild_arguments(bot):
    other = discord.Object(id=2)

    @app_commands.guilds(other)
    class Local(commands.GroupCog, name='local'):
        @app_commands.command()
        async def sub(self, interaction): ...

    class Plain(commands.Cog):
        @app_commands.command()
        async def slash(self, interaction): ...

    for cls in (Local, Plain):
        for kwargs in ({}, {'guild': GUILD}, {'guilds': [GUILD, other]}, {'guild': None}):
            await bot.add_cog(cls(), **kwargs)
            await bot.remove_cog(cls.__cog_name__, **kwargs)
            assert registered(bot) == {} and not bot.tree.get_commands(guild=other)


# ---- uses of commands while a cog is added or removed


@contextlib.asynccontextmanager
async def connected():
    """A bot that gets messages and interactions."""
    world = World()
    app = Application(commands.Bot(**BOT), 900, world)
    with wall(world.local):
        async with app.connected(memory=True):
            yield app


def checking_cog(name, log, gates, once):
    """A cog with a check for all commands of the bot. The check waits if the test holds it."""

    class Checks(commands.Cog, name=name):
        pass

    async def check(self, ctx):
        log.append(name)
        if name in gates.hold:
            await gates.wait(name)
        return True

    setattr(Checks, 'bot_check_once' if once else 'bot_check', check)
    return Checks()


@pytest.mark.parametrize('once', [False, True], ids=['bot_check', 'bot_check_once'])
@pytest.mark.parametrize('kind', ['text', 'slash'])
@pytest.mark.parametrize('gone', ['first', 'second', 'replaced'])
async def test_removing_a_check_skips_no_check_of_a_running_use(gates, gone, kind, once):
    """The first check began when all three were there, so this use needs them all. Later uses need those that are left."""
    async with connected() as app:
        bot, log = app.bot, []
        gates.hold = {'first'}
        for name in ('first', 'second', 'third'):
            await bot.add_cog(checking_cog(name, log, gates, once))

        @bot.hybrid_command()
        async def echo(ctx):
            log.append('echo')

        app.register()
        app.invoke(kind, 'echo', 1)
        await gates.until('first')
        if gone == 'replaced':
            await bot.add_cog(checking_cog('second', log, gates, once), override=True)
        else:
            await bot.remove_cog(gone)
        gates.release('first')
        await settle()
        assert log == ['first', 'second', 'third', 'echo']

        log.clear()
        app.invoke(kind, 'echo', 1)
        await settle()
        left = [name for name in ('first', 'second', 'third') if name != gone]
        assert log == (['first', 'third', 'second'] if gone == 'replaced' else left) + ['echo']


@pytest.mark.parametrize('kind', ['text', 'slash'])
async def test_each_list_of_checks_counts_from_its_first_check(gates, kind):
    """Checks that run once are a list of their own. A cog that goes while they run takes its check in the other list along."""
    async with connected() as app:
        bot, log = app.bot, []
        gates.hold = {'once', 'second'}
        for name, once in (('once', True), ('first', False), ('second', False), ('third', False)):
            await bot.add_cog(checking_cog(name, log, gates, once))

        @bot.hybrid_command()
        async def echo(ctx):
            log.append('echo')

        app.register()
        app.invoke(kind, 'echo', 1)
        await gates.until('once')
        await bot.remove_cog('first')
        gates.release('once')
        await gates.until('second')
        await bot.remove_cog('third')
        gates.release('second')
        await settle()
        assert log == ['once', 'second', 'third', 'echo']


async def test_removing_a_check_of_the_bot_skips_no_check(gates):
    """A check can also remove itself."""
    async with connected() as app:
        bot, log = app.bot, []

        @bot.check
        def once(ctx):
            log.append('once')
            bot.remove_check(once)
            return True

        @bot.check
        def refuses(ctx):
            log.append('refuses')
            return False

        @bot.command()
        async def echo(ctx):
            log.append('echo')

        @bot.event
        async def on_command_error(ctx, error):
            log.append(type(error).__name__)

        app.invoke('text', 'echo', 1)
        await settle()
        assert log == ['once', 'refuses', 'CheckFailure']


class Catalog(commands.GroupCog, group_name='catalog'):
    """Each of its hooks and commands writes down what it does."""

    def __init__(self, gates, log):
        self.gates, self.log = gates, log
        self.ready = False

    async def cog_load(self):
        await self.gates.wait('load')
        self.ready = True
        if 'load' in self.gates.fail:
            raise RuntimeError

    async def interaction_check(self, interaction):
        self.log.append(('check', self.ready))
        return True

    async def cog_before_invoke(self, ctx):
        self.log.append(('before', self.ready))

    async def cog_after_invoke(self, ctx):
        self.log.append(('after', self.ready))

    @commands.hybrid_command()
    async def both(self, ctx):
        self.log.append(('both', self.ready))

    @app_commands.command()
    async def slash(self, interaction):
        self.log.append(('slash', self.ready))


USES = {
    'catalog both': [('check', True), ('before', True), ('both', True), ('after', True)],
    'catalog slash': [('check', True), ('slash', True)],
}


@pytest.mark.parametrize('name', list(USES))
@pytest.mark.parametrize('override', [False, True])
async def test_slash_commands_of_a_group_cog_wait_for_cog_load(gates, caplog, override, name):
    """Discord still offers the commands of the time before, so users can choose them while the cog loads."""
    async with connected() as app:
        bot, log = app.bot, []
        gates.release('load')
        await bot.add_cog(Catalog(gates, log))
        app.register()
        if not override:
            await bot.remove_cog('Catalog')
        gates.close('load')
        adding = await gates.start(bot.add_cog(Catalog(gates, log), override=override))
        assert registered(bot) == {}  # so a sync doesn't tell Discord about commands that nobody can use yet
        app.slash(name, 1)
        await settle()
        assert log == []
        assert "Application command 'catalog' not found" in caplog.text
        gates.release('load')
        await finish(adding)
        app.slash(name, 1)
        await settle()
        assert log == USES[name]


@pytest.mark.parametrize('how', ['taken', 'overridden', 'failed override'])
async def test_group_cog_whose_slash_command_is_taken(bot, gates, how):
    """This is found after cog_load, as for other cogs. So cog_unload undoes it, and a failed cog_load replaces nothing."""
    other = slash_command('group')
    bot.tree.add_command(other)
    if how == 'failed override':
        gates.fail.add('load')
    result = await outcome(bot.add_cog(Group(gates), override=how != 'taken'))
    assert result == {'taken': 'CommandAlreadyRegistered', 'overridden': 'ok', 'failed override': 'RuntimeError'}[how]
    assert gates.log == (['unload'] if how == 'taken' else [])
    assert (bot.tree.get_command('group') is other) == (how != 'overridden')
    if how != 'overridden':
        assert registered(bot) == {'global slash commands': ['group']}


# Steps of the code below, and who waits there
class Steps:
    def __init__(self):
        self.waiting = {}

    async def wait(self, who):
        self.waiting[who] = future = asyncio.get_running_loop().create_future()
        await future


def make_versions(bot, steps, log):
    """Two kinds of cogs with a check for all commands. Each cog has a number, and waits where the user's code can wait."""

    class Base:
        def __init__(self, version):
            self.version = version
            self.ready = False

        async def cog_load(self):
            await steps.wait(self.__cog_name__)
            self.ready = True

        async def note(self, what):
            log.append((self.__cog_name__, self.version, what, self.ready))

        async def bot_check(self, ctx):
            await self.note('check')
            await steps.wait('use')
            return True

    class Plain(Base, commands.Cog): ...

    class Grouped(Base, commands.GroupCog, group_name='grouped'):
        async def cog_before_invoke(self, ctx):
            await self.note('before')

        async def cog_after_invoke(self, ctx):
            await self.note('after')

        @commands.hybrid_command()
        async def own(self, ctx):
            await self.note('callback')
            await steps.wait('use')

    return {'Plain': Plain, 'Grouped': Grouped}


def orders(counts):
    """Every order of the steps of some tasks, if each has this many."""
    if not any(counts.values()):
        yield []
    for who, count in counts.items():
        if count:
            for rest in orders({**counts, who: count - 1}):
                yield [who, *rest]


@pytest.mark.parametrize('name', ['main', 'grouped own'])
@pytest.mark.parametrize('plain', ['remove', 'replace'])
@pytest.mark.parametrize('grouped', ['remove', 'replace'])
async def test_use_of_a_command_in_every_order_with_changes_of_cogs(name, plain, grouped):
    """Whatever happens to the cogs later, a use runs what the bot had when it began, and no cog before its cog_load ended.

    The model in specs/extension-lifecycle has the same steps, and more of them.
    """
    async with connected() as app:
        bot, steps, log = app.bot, Steps(), []
        kinds = make_versions(bot, steps, log)

        @bot.hybrid_command()
        async def main(ctx):
            log.append('main')
            await steps.wait('use')

        async def go_on(who):
            future = steps.waiting.pop(who, None)
            if future is not None:
                future.set_result(None)
            await settle()
            return future is not None

        async def add(kind, version):
            task = asyncio.create_task(bot.add_cog(kinds[kind](version), override=True))
            await settle()
            return task

        changes = {'Plain': plain, 'Grouped': grouped}
        # A use has the steps "begin", two checks and the callback. A change begins, and one that adds a cog also waits for cog_load
        counts = {'use': 4, **{kind: {'remove': 1, 'replace': 2}[change] for kind, change in changes.items()}}
        first = True
        for order in orders(counts):
            for kind in kinds:
                task = await add(kind, 1)
                await go_on(kind)
                await task
            if first:
                app.register()
                first = False
            log.clear()
            begun, expected, tasks = set(), None, []
            for who in order:
                if who in begun:
                    await go_on(who)
                elif who == 'use':
                    there = [(kind, bot.get_cog(kind).version) for kind in checks_in_order(bot)]
                    expected = [(*cog, 'check', True) for cog in there]
                    if name == 'main':
                        expected += ['main']
                    elif bot.get_cog('Grouped') is None:
                        expected = []
                    else:
                        cog = ('Grouped', bot.get_cog('Grouped').version)
                        expected += [(*cog, what, True) for what in ('before', 'callback', 'after')]
                    app.slash(name, 1)
                    await settle()
                elif changes[who] == 'remove':
                    await bot.remove_cog(who)
                else:
                    tasks.append(await add(who, 2))
                begun.add(who)
            assert not steps.waiting, order
            await asyncio.gather(*tasks)
            assert log == expected, order
            for kind in kinds:
                await bot.remove_cog(kind)


def checks_in_order(bot):
    return [check.__self__.__cog_name__ for check in bot._checks]
