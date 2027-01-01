"""
The MIT License (MIT)

Copyright (c) 2015-present Rapptz

Permission is hereby granted, free of charge, to any person obtaining a
copy of this software and associated documentation files (the "Software"),
to deal in the Software without restriction, including without limitation
the rights to use, copy, modify, merge, publish, distribute, sublicense,
and/or sell copies of the Software, and to permit persons to whom the
Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS
OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
DEALINGS IN THE SOFTWARE.
"""

from __future__ import annotations

import asyncio
import itertools
import sys

import discord
from discord import app_commands
from discord.ext import commands
from discord.ext.commands.view import StringView
import pytest

from fakes import payloads
from fakes.messages import MessageStore


def make_context(text: str = '') -> commands.Context:
    bot = commands.Bot('!', intents=discord.Intents.none())
    data = MessageStore().write({'content': f'!test {text}'}, 1_700_000_000, '30', author=payloads.user(1))
    message = discord.Message(state=bot._connection, channel=bot.get_partial_messageable(30), data=data)
    return commands.Context(message=message, bot=bot, view=StringView(text), prefix='!', invoked_with='test')


def subcommands(group) -> set:
    """The names of all subcommands of a hybrid group, which have to be the same as text and as slash commands."""

    def fallbacks(group):
        groups = [command for command in group.commands if isinstance(command, commands.HybridGroup)]
        return {f'{g.qualified_name} {g.fallback}' for g in (group, *groups) if g.fallback}

    text = {command.qualified_name for command in group.walk_commands()}
    slash = {command.qualified_name for command in group.app_command.walk_commands()}
    assert slash == text | fallbacks(group)
    return text


def refuse(ctx: commands.Context) -> bool:
    return False


@pytest.mark.parametrize('kind', [commands.command, commands.group, commands.hybrid_command, commands.hybrid_group])
@pytest.mark.parametrize('place', ['above', 'below', 'add_check'])
@pytest.mark.asyncio
async def test_update_keeps_checks(kind, place):
    async def test(ctx):
        ran.append(ctx)

    ran = []
    if place == 'below':
        command = kind()(commands.check(refuse)(test))
    else:
        command = kind()(test)
        if place == 'above':
            command = commands.check(refuse)(command)
        else:
            command.add_check(refuse)

    for text in ('first', 'second'):
        command.update(help=text)
        assert command.help == text
        assert command.checks == [refuse]
        with pytest.raises(commands.CheckFailure):
            await command.invoke(make_context())
    assert ran == []


def test_update_keeps_removed_checks_removed():
    @commands.command()
    @commands.check(refuse)
    async def test(ctx):
        ...

    test.remove_check(refuse)
    test.update(help='new')
    assert test.checks == []


def test_update_keeps_the_order_of_checks():
    checks = [lambda ctx, i=i: True for i in range(3)]

    @commands.command()
    @commands.check(checks[2])
    @commands.check(checks[1])
    @commands.check(checks[0])
    async def test(ctx):
        ...

    before = test.checks.copy()
    for _ in range(2):
        test.update(help='new')
        assert test.checks == before
        assert test.copy().checks == before


def test_update_can_replace_checks():
    def other(ctx):
        return True

    @commands.check(refuse)
    @commands.command()
    async def test(ctx):
        ...

    test.update(checks=[other])
    assert test.checks == [other]
    test.update(help='new')
    assert test.checks == [other]


class Hooks:
    """Hooks that write down when they run."""

    def __init__(self):
        self.calls = []
        self.before, self.after, self.callback = map(self._step, ('before', 'after', 'callback'))

    def _step(self, name):
        async def step(ctx):
            self.calls.append(name)

        return step


@pytest.mark.parametrize('kind', [commands.command, commands.group, commands.hybrid_command, commands.hybrid_group])
@pytest.mark.parametrize('place', ['above', 'below', 'method'])
@pytest.mark.asyncio
async def test_update_keeps_hooks(kind, place):
    hooks = Hooks()

    async def test(ctx):
        await hooks.callback(ctx)

    if place == 'below':
        command = kind()(commands.before_invoke(hooks.before)(commands.after_invoke(hooks.after)(test)))
    elif place == 'above':
        command = commands.before_invoke(hooks.before)(commands.after_invoke(hooks.after)(kind()(test)))
    else:
        command = kind()(test)
        command.before_invoke(hooks.before)
        command.after_invoke(hooks.after)

    command.update(help='new')
    command.update(description='new')
    await command.invoke(make_context())
    assert hooks.calls == ['before', 'callback', 'after']


@pytest.mark.asyncio
async def test_update_keeps_a_hook_that_replaced_a_decorator():
    old, new = Hooks(), Hooks()

    @commands.command()
    @commands.before_invoke(old.before)
    async def test(ctx):
        await new.callback(ctx)

    test.before_invoke(new.before)
    test.update(help='new')
    await test.invoke(make_context())
    assert old.calls == []
    assert new.calls == ['before', 'callback']


@pytest.mark.asyncio
async def test_update_keeps_hooks_of_a_cog():
    calls = []

    class Database(commands.Cog):
        def __init__(self, name):
            self.name = name

        @commands.command()
        async def test(self, ctx):
            calls.append((self.name, 'callback'))

        @test.before_invoke
        async def connect(self, ctx):
            calls.append((self.name, 'before'))

        @test.after_invoke
        async def close(self, ctx):
            calls.append((self.name, 'after'))

    one, two = Database('one'), Database('two')
    for cog in (one, two):
        await commands.Bot('!', intents=discord.Intents.none()).add_cog(cog)
    one.test.update(help='new')
    for cog in (one, two):
        await cog.test.invoke(make_context())
    assert calls == [(name, step) for name in ('one', 'two') for step in ('before', 'callback', 'after')]


@pytest.mark.parametrize('fails', [False, True])
@pytest.mark.asyncio
async def test_update_while_a_command_runs_keeps_its_after_hook(fails):
    hooks = Hooks()

    @commands.command()
    async def test(ctx):
        test.update(help='new')
        if fails:
            raise ValueError

    test.before_invoke(hooks.before)
    test.after_invoke(hooks.after)
    if fails:
        with pytest.raises(commands.CommandInvokeError):
            await test.invoke(make_context())
    else:
        await test.invoke(make_context())
    assert hooks.calls == ['before', 'after']


@pytest.mark.parametrize('kind', [commands.group, commands.hybrid_group])
@pytest.mark.asyncio
async def test_update_keeps_subcommands(kind):
    calls = []

    @kind(invoke_without_command=True)
    async def group(ctx):
        calls.append('group')

    @group.command(aliases=['other'])
    async def child(ctx):
        calls.append('child')

    group.update(help='new')
    assert group.help == 'new'
    assert group.all_commands == {'child': child, 'other': child}
    for text in ('child', 'other', ''):
        await group.invoke(make_context(text))
    assert calls == ['child', 'child', 'group']


def test_update_can_make_a_group_case_insensitive():
    @commands.group()
    async def group(ctx):
        ...

    @group.command(name='Child')
    async def child(ctx):
        ...

    group.update(case_insensitive=True)
    assert group.get_command('CHILD') is child


@pytest.mark.parametrize('aliases', [[], ['Other']])
def test_update_to_case_insensitive_refuses_conflicts(aliases):
    @commands.group()
    async def group(ctx):
        ...

    @group.command(name='First' if aliases else 'Child', aliases=aliases)
    async def first(ctx):
        ...

    @group.command(name='other' if aliases else 'child')
    async def second(ctx):
        ...

    before = dict(group.all_commands)
    with pytest.raises(commands.CommandRegistrationError):
        group.update(case_insensitive=True, help='new')
    assert group.all_commands == before
    assert group.help != 'new'
    assert not group.case_insensitive


@pytest.mark.parametrize('names, alias', [(('Name', []), False), (('second', ['Name']), True)])
def test_error_says_whether_an_alias_is_the_conflict(names, alias):
    @commands.group()
    async def group(ctx):
        ...

    async def child(ctx):
        ...

    group.command(name='name')(child)
    group.command(name=names[0], aliases=names[1])(child)
    with pytest.raises(commands.CommandRegistrationError) as raised:
        group.update(case_insensitive=True)
    assert raised.value.name == 'Name'
    assert raised.value.alias_conflict == alias


def test_update_can_make_a_group_case_sensitive():
    @commands.group(case_insensitive=True)
    async def group(ctx):
        ...

    @group.command(name='Child', aliases=['Other', 'Removed'])
    async def child(ctx):
        ...

    group.remove_command('Removed')
    group.update(case_insensitive=False)
    assert group.all_commands == {'Child': child, 'Other': child}
    assert group.remove_command('Child') is child
    assert group.all_commands == {}


@pytest.mark.asyncio
async def test_update_in_a_cog():
    class Cog(commands.Cog):
        @commands.check(refuse)
        @commands.group()
        async def group(self, ctx):
            ...

        @group.command()
        async def child(self, ctx):
            ...

    first, second = Cog(), Cog()
    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None)
    await bot.add_cog(first)
    first.group.update(help='new')
    assert first.group.cog is first
    assert first.group.all_commands == {'child': first.child}
    assert second.group.help != 'new'
    with pytest.raises(commands.CheckFailure):
        await first.group.invoke(make_context())


def make_hybrid_group():
    """A function, since each test changes the commands."""

    @commands.hybrid_group(fallback='get')
    async def group(ctx):
        ...

    @group.command()
    async def child(ctx):
        ...

    @group.group(fallback='show')
    async def nested(ctx):
        ...

    @nested.command()
    async def leaf(ctx):
        ...

    return group


ALL = {'group child', 'group nested', 'group nested leaf'}


@pytest.mark.parametrize('name', ['group', 'nested'])
@pytest.mark.parametrize('registered', ['before', 'after'])
def test_update_keeps_slash_subcommands(registered, name):
    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None)
    group = make_hybrid_group()
    updated = group if name == 'group' else group.get_command(name)
    if registered == 'before':
        bot.add_command(group)
    for text in ('first', 'second'):
        updated.update(description=text)
        assert subcommands(group) == ALL
    if registered == 'after':
        bot.add_command(group)

    assert bot.tree.get_command('group') is group.app_command
    nested = group.get_command('nested')
    assert group.app_command.get_command('nested') is nested.app_command
    assert nested.app_command.parent is group.app_command
    # What Discord gets
    payload = bot.tree.get_command('group').to_dict(bot.tree)
    if name == 'nested':
        payload = next(option for option in payload['options'] if option['name'] == 'nested')
    assert payload['description'] == 'second'
    descriptions = {option['name']: option['description'] for option in payload['options']}
    others = {'child', 'nested'} if name == 'group' else {'leaf'}
    assert descriptions == {updated.fallback: 'second', **dict.fromkeys(others, '…')}


@pytest.mark.parametrize('name', ['group', 'nested'])
@pytest.mark.parametrize('loaded', ['before', 'after'])
@pytest.mark.asyncio
async def test_update_keeps_slash_subcommands_in_a_cog(loaded, name):
    class Cog(commands.Cog):
        @commands.hybrid_group(fallback='get')
        async def group(self, ctx):
            ...

        @group.command()
        async def child(self, ctx):
            ...

        @group.group(fallback='show')
        async def nested(self, ctx):
            ...

        @nested.command()
        async def leaf(self, ctx):
            ...

    first, second = Cog(), Cog()
    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None)
    if loaded == 'before':
        await bot.add_cog(first)
    getattr(first, name).update(description='new')
    if loaded == 'after':
        await bot.add_cog(first)

    group = first.group
    assert subcommands(group) == ALL
    assert first.nested.parent is group
    assert group.app_command.get_command('nested') is first.nested.app_command
    assert group.app_command.get_command('get').wrapped is group
    assert group.app_command.get_command('get').binding is first
    assert bot.tree.get_command('group') is group.app_command
    assert getattr(first, name).app_command.description == 'new'
    assert getattr(second, name).app_command.description != 'new'


@pytest.mark.asyncio
async def test_update_keeps_slash_subcommands_in_a_group_cog():
    class Cog(commands.GroupCog):
        @commands.hybrid_group(fallback='get')
        async def group(self, ctx):
            ...

        @group.command()
        async def child(self, ctx):
            ...

    cog = Cog()
    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None)
    await bot.add_cog(cog)
    cog.group.update(description='new')
    slash = bot.tree.get_command('cog').get_command('group')
    assert slash is cog.group.app_command
    assert slash.description == 'new'
    assert [command.qualified_name for command in slash.commands] == ['cog group get', 'cog group child']


def test_update_of_a_subcommand_keeps_its_parent():
    @commands.group()
    async def group(ctx):
        ...

    @commands.command()
    async def child(ctx):
        ...

    group.add_command(child)
    child.update(help='new')
    assert child.parent is group
    assert child.qualified_name == 'group child'


@pytest.mark.parametrize('before', [None, 'get'])
@pytest.mark.parametrize('after', [None, 'get', 'other', app_commands.locale_str('other')])
def test_update_can_change_the_fallback_command(before, after):
    @commands.hybrid_group(fallback=before)
    async def group(ctx):
        ...

    @group.command()
    async def child(ctx):
        ...

    group.update(fallback=after)
    assert group.fallback == (after and str(after))
    assert subcommands(group) == {'group child'}
    if after is not None:
        command = group.app_command.get_command(str(after))
        assert command.wrapped is group
        assert command.parent is group.app_command


@pytest.mark.parametrize('before', [None, 'get'])
def test_update_refuses_the_name_of_a_subcommand_as_fallback(before):
    @commands.hybrid_group(fallback=before)
    async def group(ctx):
        ...

    @group.command()
    async def child(ctx):
        ...

    with pytest.raises(commands.CommandRegistrationError):
        group.update(fallback='child', description='new')
    assert group.fallback == before
    assert group.app_command.description != 'new'
    assert subcommands(group) == {'group child'}


def test_update_refuses_a_fallback_for_a_full_group():
    @commands.hybrid_group()
    async def group(ctx):
        ...

    async def child(ctx):
        ...

    for i in range(25):
        group.command(name=f'child{i}')(child)
    with pytest.raises(ValueError):
        group.update(fallback='get')
    assert group.fallback is None
    assert len(subcommands(group)) == 25


@pytest.mark.asyncio
async def test_update_keeps_what_was_set_on_the_slash_group():
    @commands.hybrid_group(fallback='get')
    async def group(ctx, value: str = ''):
        ...

    @group.autocomplete('value')
    async def complete(interaction, current):
        return []

    @group.app_command.command()
    async def only_slash(interaction: discord.Interaction):
        ...

    group.app_command.guild_only = True
    group.update(description='new')
    assert group.app_command.guild_only
    assert group.app_command.get_command('only_slash') is only_slash
    assert group.app_command.get_command('get').get_parameter('value').autocomplete


def test_update_can_give_a_group_a_slash_group():
    @commands.hybrid_group(with_app_command=False)
    async def group(ctx):
        ...

    @group.command()
    async def child(ctx):
        ...

    @group.command(with_app_command=False)
    async def only_text(ctx):
        ...

    group.update(with_app_command=True)
    assert [command.name for command in group.app_command.commands] == ['child']
    assert set(group.all_commands) == {'child', 'only_text'}


def test_update_can_take_the_slash_group_away():
    @commands.hybrid_group(fallback='get')
    async def group(ctx):
        ...

    @group.command()
    async def child(ctx):
        ...

    group.update(with_app_command=False)
    assert not group.app_command
    assert group.all_commands == {'child': child}


def find_slash_command(bot: commands.Bot, path: str, guild=None):
    """What an interaction for this command runs."""
    *groups, last = path.split()
    option = {'name': last, 'type': 1, 'options': []}
    for name in reversed(groups):
        option = {'name': name, 'type': 2, 'options': [option]}
    data = {**option, 'type': 1}
    if guild is not None:
        data['guild_id'] = guild
    return bot.tree._get_app_command_options(data)[0]


def slash_paths(tree: app_commands.CommandTree, guild=None) -> set:
    """All slash commands by the names that sync() sends to Discord."""

    def walk(option, prefix=''):
        path = prefix + option['name']
        options = [o for o in option['options'] if o['type'] in (1, 2)]
        return set().union(*(walk(o, path + ' ') for o in options)) if options else {path}

    guild = guild and discord.Object(guild)
    return set().union(*(walk(command.to_dict(tree)) for command in tree.get_commands(guild=guild)))


@pytest.mark.parametrize('name', ['group', 'nested'])
@pytest.mark.parametrize('guild', [None, 7])
def test_renamed_group_works_under_its_old_name_until_it_is_added_again(name, guild):
    """That is so for text commands: the bot or the group knows them by the name they were added with."""
    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None)
    group = make_hybrid_group()
    if guild:
        group.update(guild_ids=[guild])
    bot.add_command(group)
    parent, renamed = (bot, group) if name == 'group' else (group, group.get_command('nested'))
    old = {'group get', 'group child', 'group nested show', 'group nested leaf'}
    kwargs = {'guild_ids': [guild]} if guild and name == 'group' else {}

    slash = renamed.app_command
    renamed.update(name='new', description='first', **kwargs)
    assert renamed.name == 'new' and slash.name == name and slash.description == 'first'
    assert parent.get_command(name) is renamed and parent.get_command('new') is None
    renamed.update(name=app_commands.locale_str('new'), description='second', fallback='other', **kwargs)
    assert renamed.app_command is slash and slash.description == 'second'
    assert slash.name == slash._locale_name.message == name
    old = {path.replace('get' if name == 'group' else 'show', 'other') for path in old}

    # Later changes of its subcommands are for both names
    @renamed.command()
    async def later(ctx):
        ...

    renamed.remove_command('child' if name == 'group' else 'leaf')
    old = {path for path in old if path != ('group child' if name == 'group' else 'group nested leaf')}
    old.add('group later' if name == 'group' else 'group nested later')
    assert slash_paths(bot.tree, guild) == old
    assert {find_slash_command(bot, path, guild).name for path in old} == {path.split()[-1] for path in old}

    assert parent.remove_command(name) is renamed
    parent.add_command(renamed)
    assert parent.get_command('new') is renamed and parent.get_command(name) is None
    assert renamed.app_command._locale_name.message == 'new'
    new = {path.replace(name, 'new') for path in old}
    assert slash_paths(bot.tree, guild) == new
    assert {find_slash_command(bot, path, guild).qualified_name for path in new} == new


@pytest.mark.parametrize('name', ['group', 'nested'])
def test_rename_before_the_group_is_added(name):
    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None)
    group = make_hybrid_group()
    nested = group.get_command('nested')
    if name == 'nested':
        group.remove_command('nested')
    (group if name == 'group' else nested).update(name='new')
    if name == 'nested':
        group.add_command(nested)
    bot.add_command(group)
    paths = {path.replace(name, 'new') for path in ('group get', 'group child', 'group nested show', 'group nested leaf')}
    assert slash_paths(bot.tree) == paths
    assert {find_slash_command(bot, path).qualified_name for path in paths} == paths


def test_new_name_can_be_taken_back_before_the_group_is_added_again():
    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None)
    group = make_hybrid_group()
    bot.add_command(group)
    slash = group.app_command
    group.update(name='new')
    group.update(name='group', description='changed')
    bot.remove_command('group')
    bot.add_command(group)
    assert bot.tree.get_command('group') is group.app_command is slash
    assert slash.description == 'changed'


@pytest.mark.parametrize('before, after', [(None, [7]), ([7], [8, 9]), ([7, 8], [8, 9])])
def test_new_guilds_wait_until_the_group_is_added_again(before, after):
    """The command tree doesn't move the slash group, so the group has to know where it is."""
    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None)
    group = make_hybrid_group()
    if before:
        group.update(guild_ids=before)
    bot.add_command(group)

    def places():
        return [guild for guild in (None, 7, 8, 9) if slash_paths(bot.tree, guild)]

    assert places() == (before or [None])
    group.update(guild_ids=after)
    group.update(description='changed')
    assert places() == (before or [None])
    assert all(command.description == 'changed' for command in bot.tree.get_commands(guild=before and discord.Object(before[0])))
    bot.remove_command('group')
    assert places() == []
    bot.add_command(group)
    assert places() == after
    group.update(guild_ids=before)
    group.update(guild_ids=after)  # taken back
    slash = group.app_command
    bot.remove_command('group')
    assert places() == []
    bot.add_command(group)
    assert places() == after and group.app_command is slash


@pytest.mark.asyncio
async def test_new_guilds_of_a_group_in_a_cog():
    class Cog(commands.Cog):
        @commands.hybrid_group(guild_ids=[7])
        async def group(self, ctx):
            ...

        @group.command()
        async def child(self, ctx):
            ...

    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None)
    cog = Cog()
    await bot.add_cog(cog)
    cog.group.update(guild_ids=[8])
    await bot.remove_cog('Cog')
    assert not slash_paths(bot.tree, 7)
    await bot.add_cog(cog)
    assert not slash_paths(bot.tree, 7) and slash_paths(bot.tree, 8) == {'group child'}
    assert find_slash_command(bot, 'group child', 8).binding is cog


def test_group_that_is_added_again_leaves_the_copies_in_the_tree_alone():
    """remove_command() doesn't remove what copy_global_to() has copied."""
    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None)
    group = make_hybrid_group()
    bot.add_command(group)
    bot.tree.copy_global_to(guild=discord.Object(7))
    group.update(name='new')
    bot.remove_command('group')
    bot.add_command(group)
    for path in slash_paths(bot.tree, 7) | slash_paths(bot.tree):
        assert find_slash_command(bot, path, 7)
    assert {path.split()[0] for path in slash_paths(bot.tree, 7)} == {'group'}
    assert {path.split()[0] for path in slash_paths(bot.tree)} == {'new'}


def test_rename_to_the_name_of_another_command():
    """The other one keeps its name, as with text commands."""
    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None)
    group = make_hybrid_group()
    bot.add_command(group)

    @bot.hybrid_command()
    async def other(ctx):
        ...

    group.update(name='other')
    assert find_slash_command(bot, 'other') is other.app_command
    assert find_slash_command(bot, 'group child') is group.get_command('child').app_command
    bot.remove_command('group')
    with pytest.raises(commands.CommandRegistrationError):
        bot.add_command(group)
    assert find_slash_command(bot, 'other') is other.app_command


@pytest.mark.asyncio
async def test_renamed_group_in_a_cog_works_under_its_old_name():
    class Cog(commands.Cog):
        @commands.hybrid_group(fallback='get')
        async def group(self, ctx):
            ...

        @group.command()
        async def child(self, ctx):
            ...

    cog = Cog()
    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None)
    await bot.add_cog(cog)
    cog.group.update(name='new')
    assert slash_paths(bot.tree) == {'group get', 'group child'}
    assert find_slash_command(bot, 'group get').binding is cog
    assert find_slash_command(bot, 'group child') is cog.child.app_command


@pytest.mark.parametrize('loaded', ['before', 'after'])
@pytest.mark.asyncio
async def test_renamed_group_in_a_group_cog_works_under_its_old_name(loaded):
    class Cog(commands.GroupCog, name='cog'):
        @commands.hybrid_group()
        async def group(self, ctx):
            ...

        @group.command()
        async def child(self, ctx):
            ...

    cog = Cog()
    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None)
    if loaded == 'before':
        await bot.add_cog(cog)
    cog.group.update(name='new', description='changed')
    if loaded == 'after':
        await bot.add_cog(cog)
    assert slash_paths(bot.tree) == {'cog group child'}
    assert find_slash_command(bot, 'cog group child') is cog.child.app_command
    assert bot.tree.get_command('cog').get_command('group').description == 'changed'


def state_of(group) -> list:
    """Everything that an update can change in a group and its subcommands."""
    states = [dict(group.__dict__), dict(group.all_commands)]
    slash = [command.app_command for command in (group, *group.walk_commands()) if command.app_command]
    for command in slash:
        states.append(dict(command.__dict__))
        if isinstance(command, app_commands.Group):
            states.append(dict(command._children))
    return states


def make_text_group(callback=None):
    async def group(ctx):
        ...

    return commands.hybrid_group(name='group', with_app_command=False)(callback or group)


def test_refused_slash_group_with_a_conflict_changes_nothing():
    group = make_text_group()

    @group.command()
    async def get(ctx):
        ...

    before = state_of(group)
    with pytest.raises(commands.CommandRegistrationError):
        group.update(with_app_command=True, fallback='get', help='new')
    assert state_of(group) == before


@pytest.mark.parametrize('fallback', [None, 'get'])
def test_refused_slash_group_that_is_too_large_changes_nothing(fallback):
    group = make_text_group()

    async def child(ctx):
        ...

    for i in range(25 if fallback else 26):
        group.command(name=f'child{i}')(child)
    before = state_of(group)
    with pytest.raises(ValueError):
        group.update(with_app_command=True, fallback=fallback, help='new')
    assert state_of(group) == before
    if fallback:
        group.update(with_app_command=True)
        assert len(group.app_command.commands) == 25


@pytest.mark.parametrize('place', ['above', 'below'])
def test_refused_slash_group_that_is_too_nested_changes_nothing(place):
    """Text groups can be nested deeper if they are put together from the inside."""
    group, outer = make_text_group(), make_hybrid_group()
    if place == 'above':
        outer.remove_command('nested')

        @group.group()
        async def nested(ctx):
            ...

        outer.add_command(group)
    else:
        outer.update(name='outer')
        group.add_command(outer)
    before = state_of(group)
    with pytest.raises(ValueError):
        group.update(with_app_command=True, help='new')
    assert state_of(group) == before


@pytest.mark.parametrize('with_app_command', [False, True])
@pytest.mark.parametrize('kwargs', [{'name': 'Not Valid'}, {'fallback': 'Not Valid'}, {'fallback': 'get'}])
def test_refused_update_changes_nothing(with_app_command, kwargs):
    async def callback(ctx, *, argument: dict[str, int]):  # Slash commands can't have it
        ...

    async def child(ctx):
        ...

    group = make_text_group(callback)
    if with_app_command:
        group = commands.hybrid_group(name='group')(callback)
    group.command()(child)
    before = state_of(group)
    with pytest.raises((TypeError, ValueError)):
        group.update(with_app_command=True, help='new', **kwargs)
    assert state_of(group) == before


def first(ctx):
    return True


def second(ctx):
    return True


KINDS = [commands.command, commands.group, commands.hybrid_command, commands.hybrid_group]


@pytest.mark.parametrize('kind', KINDS)
def test_refused_update_of_any_command_changes_nothing(kind):
    @kind()
    @commands.check(first)
    @commands.check(second)
    async def command(ctx):
        ...

    command.add_check(refuse)
    refused = [{'help': 'new', 'cooldown': 'not a cooldown'}, {'aliases': 'not a list'}]
    if kind in (commands.hybrid_command, commands.hybrid_group):
        refused.append({'name': 'Not Valid', 'help': 'new'})
    before = dict(command.__dict__)
    for kwargs in refused:
        with pytest.raises((TypeError, ValueError)):
            command.update(**kwargs)
        assert command.__dict__ == before
        assert command.checks == [first, second, refuse]


def test_refused_slash_group_keeps_the_order_of_checks():
    @commands.hybrid_group(with_app_command=False)
    @commands.check(first)
    @commands.check(second)
    async def group(ctx):
        ...

    @group.command()
    async def get(ctx):
        ...

    with pytest.raises(commands.CommandRegistrationError):
        group.update(with_app_command=True, fallback='get')
    assert group.checks == [first, second]


@pytest.mark.parametrize('kind', KINDS)
def test_commands_with_the_same_callback_have_their_own_checks(kind):
    @commands.check(first)
    @commands.check(second)
    async def callback(ctx):
        ...

    one, two = kind(name='one')(callback), kind(name='two')(callback)
    copy = one.copy()
    assert one.checks == two.checks == copy.checks == [first, second]
    two.add_check(refuse)
    assert one.checks == copy.checks == [first, second]


def test_commands_with_the_same_kwargs_have_their_own_checks():
    async def callback(ctx):
        ...

    checks = [first]
    one, two = (commands.command(name=name, checks=checks)(callback) for name in ('one', 'two'))
    one.add_check(second)
    assert one.checks == [first, second]
    assert two.checks == checks == [first]


def test_cog_instances_have_their_own_checks():
    class Cog(commands.Cog):
        @commands.command()
        @commands.check(first)
        @commands.check(second)
        async def command(self, ctx):
            ...

    one = Cog()
    assert one.command.checks == [first, second]
    two = Cog()
    two.command.add_check(refuse)
    assert one.command.checks == [first, second]


@pytest.mark.parametrize('loaded', ['before', 'between', 'after'])
@pytest.mark.asyncio
async def test_updates_after_a_new_name_reach_the_slash_group_of_a_group_cog(loaded):
    """The cog keeps the group under its old name, so later changes have to go to that one."""

    class Cog(commands.GroupCog, name='cog'):
        @commands.hybrid_group()
        async def group(self, ctx):
            ...

        @group.command()
        async def child(self, ctx):
            ...

    cog = Cog()
    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None)
    if loaded == 'before':
        await bot.add_cog(cog)
    cog.group.update(name='new')
    if loaded == 'between':
        await bot.add_cog(cog)
    cog.group.update(name='new', description='changed')

    async def later(ctx):
        ...

    cog.group.command()(later)
    if loaded == 'after':
        await bot.add_cog(cog)
    slash = bot.tree.get_command('cog').get_command('group')
    assert slash is cog.group.app_command
    assert slash.description == 'changed'
    assert slash_paths(bot.tree) == {'cog group child', 'cog group later'}


@pytest.mark.parametrize('how', ['decorator', 'add_command'])
def test_new_slash_group_knows_its_parent(how):
    outer = make_hybrid_group()
    make = outer.group if how == 'decorator' else commands.hybrid_group

    @make(with_app_command=False)
    async def inner(ctx):
        ...

    if how == 'add_command':
        outer.add_command(inner)

    @inner.command()
    async def child(ctx):
        ...

    inner.update(with_app_command=True)
    assert inner.app_command.parent is outer.app_command
    assert inner.app_command.qualified_name == 'group inner'
    assert child.app_command.qualified_name == 'group inner child'


@pytest.mark.parametrize('guild', [None, 7])
def test_new_name_applies_at_once_if_the_group_was_never_added(guild):
    """The slash group can be put into the command tree without the text command."""
    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None)
    group = make_hybrid_group()
    group.update(name='new', guild_ids=guild and [guild])
    assert group.app_command.name == 'new'
    bot.tree.add_command(group.app_command)
    paths = {'new get', 'new child', 'new nested show', 'new nested leaf'}
    assert slash_paths(bot.tree, guild) == paths
    assert {find_slash_command(bot, path, guild).qualified_name for path in paths} == paths


@pytest.mark.parametrize('kwargs', [{'name': 'new'}, {'guild_ids': [7]}])
def test_a_change_waits_only_once(kwargs):
    """After that, the group keeps its slash group when it is added again."""
    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None)
    group = make_hybrid_group()
    bot.add_command(group)
    group.update(**kwargs)
    bot.remove_command('group')
    bot.add_command(group)
    slash = group.app_command
    bot.remove_command(group.name)
    bot.add_command(group)
    assert group.app_command is slash


def test_copies_in_the_tree_get_later_subcommands():
    """copy_global_to() puts the same slash group into the tree of a server."""
    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None)
    group = make_hybrid_group()
    bot.add_command(group)
    bot.tree.copy_global_to(guild=discord.Object(7))
    group.update(name='new')
    bot.remove_command('group')
    bot.add_command(group)
    group.update(name='new', fallback='other')
    children = {'other', 'child', 'nested show', 'nested leaf'}
    assert slash_paths(bot.tree) == {f'new {child}' for child in children}
    assert slash_paths(bot.tree, 7) == {f'group {child}' for child in children}
    for path in slash_paths(bot.tree, 7):
        assert find_slash_command(bot, path, 7).name == path.split()[-1]


def test_new_slash_group_is_for_the_guilds_that_it_says():
    """New guilds that wait are for the slash group that the group had, not for one that is made later."""
    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None)
    group = make_hybrid_group()
    bot.add_command(group)
    group.update(guild_ids=[7])
    group.update(with_app_command=False)
    bot.remove_command('group')
    group.update(with_app_command=True, guild_ids=[8])
    slash = group.app_command
    bot.add_command(group)
    assert group.app_command is slash
    assert [guild for guild in (None, 7, 8) if slash_paths(bot.tree, guild)] == [8]


def test_update_keeps_translations():
    """A locale_str is what the translator gets."""
    group = make_hybrid_group()
    slash = group.app_command
    texts = {key: app_commands.locale_str(key) for key in ('description', 'fallback')}
    group.update(**texts)
    fallback = slash.get_command('fallback')
    assert slash._locale_description is fallback._locale_description is texts['description']
    assert fallback._locale_name is texts['fallback']
    group.update(description='plain', fallback='get')
    assert slash._locale_description.message == fallback._locale_description.message == 'plain'
    assert fallback._locale_name.message == 'get'


class Ending(app_commands.Translator):
    """Adds "-de" to every text for Germans, or the ending that a locale_str has."""

    async def translate(self, string, locale, context):
        return string.message + string.extras.get('ending', '-de') if locale is discord.Locale.german else None


async def translated(bot, name: str) -> dict:
    """What sync() sends to Discord for this slash command."""
    return await bot.tree.get_command(name).get_translated_payload(bot.tree, Ending())


def german_names(payload: dict) -> dict:
    """The German names of a slash command and its subcommands, by their English paths."""
    names = {payload['name']: payload['name_localizations'].get('de')}
    for option in payload['options']:
        if option['type'] in (1, 2):
            names.update({f'{payload["name"]} {path}': german for path, german in german_names(option).items()})
    return names


@pytest.mark.parametrize('base', [commands.Cog, commands.GroupCog])
@pytest.mark.asyncio
async def test_cog_that_is_never_updated_is_translated(base):
    """The whole payload. It was the same before Command.update kept the slash command."""
    text = app_commands.locale_str

    class Tags(base, name='tags', description='All tags'):
        @commands.hybrid_group(fallback='get', description='One tag')
        async def tag(self, ctx, word: str):
            ...

        @tag.command(description='Adds one')
        @app_commands.describe(number='How many')
        async def add(self, ctx, number: int = 1):
            ...

        @tag.command(name=text('drop', ending='-DE'), description=text('Drops one', ending='-DE'))
        async def remove(self, ctx):
            ...

        @tag.app_command.command(description='Only a slash command')
        async def slash(self, interaction):
            ...

        if base is commands.Cog:  # a GroupCog is a group itself, and Discord has no more levels

            @tag.group(fallback=text('show', ending='-DE'), description='More')
            async def more(self, ctx):
                ...

            @more.command(description='The last one')
            async def leaf(self, ctx):
                ...

    def entry(name, kind, description, *options, ending='-de', **other):
        both = {'name_localizations': {'de': name + ending}, 'description_localizations': {'de': description + ending}}
        entry = {'name': name, 'type': kind, 'description': description, **both, **other}
        return entry if kind in (3, 4) else {**entry, 'options': list(options)}

    word = entry('word', 3, '…', required=True)
    top = {'nsfw': False, 'dm_permission': True, 'default_member_permissions': None}
    top.update(contexts=None, integration_types=None)
    tag = [
        entry('get', 1, 'One tag', word),
        entry('add', 1, 'Adds one', entry('number', 4, 'How many', required=False)),
        entry('drop', 1, 'Drops one', ending='-DE'),
        entry('slash', 1, 'Only a slash command'),
    ]
    if base is commands.Cog:
        show = {**entry('show', 1, 'More'), 'name_localizations': {'de': 'show-DE'}}
        tag.append(entry('more', 2, 'More', show, entry('leaf', 1, 'The last one')))
        expected = entry('tag', 1, 'One tag', *tag, **top)
    else:
        expected = entry('tags', 1, 'All tags', entry('tag', 2, 'One tag', *tag), **top)

    def by_name(payload):
        options = {option['name']: by_name(option) for option in payload.get('options', [])}
        return {**payload, 'options': options}

    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None)
    for _ in range(2):  # the second instance comes from the same class
        await bot.add_cog(Tags())
        assert by_name(await translated(bot, expected['name'])) == by_name(expected)
        await bot.remove_cog('tags')


@pytest.mark.parametrize('name', ['label', app_commands.locale_str('label', ending='-DE')], ids=['str', 'locale_str'])
@pytest.mark.parametrize('place', ['bot', 'group', 'cog', 'nowhere'])
@pytest.mark.asyncio
async def test_new_name_of_a_group_is_translated(name, place):
    class Cog(commands.Cog):
        @commands.hybrid_group()
        async def group(self, ctx):
            ...

        @group.command()
        async def child(self, ctx):
            ...

    async def names():
        [slash] = bot.tree.get_commands()
        return {path.split()[-1]: german for path, german in german_names(await translated(bot, slash.name)).items()}

    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None)
    group = make_hybrid_group()
    renamed, parent = (group.get_command('nested'), group) if place == 'group' else (group, bot)
    if place == 'cog':
        await bot.add_cog(Cog())
        renamed = bot.get_command('group')
    elif place != 'nowhere':
        bot.add_command(group)
    old = renamed.name
    renamed.update(name=name)
    if place != 'nowhere':
        before = await names()
        assert before[old] == f'{old}-de' and 'label' not in before
        parent.remove_command(old)
    parent.add_command(renamed)
    after = await names()
    assert old not in after
    assert after['label'] == ('label-de' if isinstance(name, str) else 'label-DE')
    assert after['child'] == 'child-de'


def test_update_keeps_a_group_case_insensitive():
    @commands.group(case_insensitive=True)
    async def group(ctx):
        ...

    @group.command(name='Child')
    async def child(ctx):
        ...

    group.update(help='new')
    assert group.get_command('CHILD') is group.get_command('child') is child


def test_a_renamed_subcommand_keeps_its_place_when_the_group_becomes_case_sensitive():
    """The group knows it by its old name until it is added again, but not how that was written."""

    @commands.group(case_insensitive=True)
    async def group(ctx):
        ...

    @group.command(name='Child')
    async def child(ctx):
        ...

    child.update(name='New')
    group.update(case_insensitive=False)
    assert group.all_commands == {'child': child}


@pytest.mark.parametrize('kind', [commands.hybrid_command, commands.hybrid_group])
def test_update_keeps_the_checks_of_the_slash_command(kind):
    def allow(interaction):
        return True

    @kind()
    async def command(ctx):
        ...

    if kind is commands.hybrid_group:
        command.update(fallback='get')
    get_slash = lambda: command._fallback_command if kind is commands.hybrid_group else command.app_command
    get_slash().add_check(allow)
    get_slash()._cooldowns = cooldowns = {}  # where app_commands.checks.cooldown counts, in a cog
    command.update(help='new', **({'fallback': 'get'} if kind is commands.hybrid_group else {}))
    assert get_slash().checks == [allow]
    assert get_slash()._cooldowns is cooldowns


def everything(bot) -> list:
    """The bot, its command tree, and each command with its function and its slash command. Lists and dicts are copied."""
    commands_ = list(bot.walk_commands())
    slash = [getattr(command, name, None) for command in commands_ for name in ('app_command', '_fallback_command')]
    objects = [bot.tree, *commands_, *(command.callback for command in commands_), *filter(None, slash)]
    copy = lambda value: value.copy() if isinstance(value, (dict, list, set)) else value
    states = [{key: copy(value) for key, value in vars(thing).items()} for thing in objects]
    return [dict(bot.all_commands), dict(bot.tree._global_commands), *states]


def bot_with_hybrid(kind, inside, **kwargs):
    async def work(ctx, text: str = '', number: str = ''):
        ...

    async def child(ctx):
        ...

    bot = commands.Bot('!', intents=discord.Intents.none())
    if kind is commands.hybrid_group:
        command = kind(name='work', fallback='get', **kwargs)(work)  # only a fallback has parameters as a slash command
        command.command()(child)
    else:
        command = kind(name='work', **kwargs)(work)
    parent = bot
    if inside:
        parent = bot.hybrid_group(name='outer')(child)
    parent.add_command(command)
    return bot, command


hybrid_anywhere = pytest.mark.parametrize(
    'kind, inside', [(kind, inside) for kind in (commands.hybrid_command, commands.hybrid_group) for inside in (False, True)]
)


@hybrid_anywhere
@pytest.mark.parametrize('with_app_command', [False, True])
@pytest.mark.parametrize(
    'names', [{'missing': 'other'}, {'text': 'Not Valid'}, {'text': 'number'}, {'text': 'same', 'number': 'same'}]
)
def test_update_that_is_refused_for_the_name_of_a_parameter_changes_nothing(kind, inside, with_app_command, names):
    bot, command = bot_with_hybrid(kind, inside, with_app_command=with_app_command)
    app_commands.rename(**names)(command.callback)  # nothing checks these before the next slash command is made
    before = everything(bot)
    with pytest.raises(ValueError):
        command.update(with_app_command=True, help='new', aliases=['w'])
    assert everything(bot) == before


@hybrid_anywhere
@pytest.mark.parametrize(
    'created, change',
    [({}, {'name': 'new', 'description': 'new'}), ({'with_app_command': False}, {'with_app_command': True})],
)
def test_update_that_fails_anywhere_in_the_slash_command_changes_nothing(kind, inside, created, change):
    """The first call into discord.app_commands fails, then in another update the second one, and so on."""

    class Failure(Exception):
        pass

    def fail(frame, event, arg):
        nonlocal calls
        if event == 'call' and frame.f_globals['__name__'].startswith('discord.app_commands'):
            calls += 1
            if calls == failing:
                raise Failure

    for failing in itertools.count(1):
        calls = 0
        bot, command = bot_with_hybrid(kind, inside, **created)
        before, trace = everything(bot), sys.gettrace()
        sys.settrace(fail)
        try:
            command.update(**change)
        except Failure:
            pass
        else:
            break
        finally:
            sys.settrace(trace)
        assert everything(bot) == before
    assert 20 < failing == calls + 1


@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('place', ['bot', 'group'])
@pytest.mark.parametrize('case_insensitive', [False, True])
def test_removing_a_command_takes_away_the_aliases_that_it_was_added_with(kind, place, case_insensitive):
    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None, case_insensitive=case_insensitive)
    home = bot

    async def callback(ctx):
        ...

    if place == 'group':
        home = commands.hybrid_group(name='home', case_insensitive=case_insensitive)(callback)
        if not kind.__name__.startswith('hybrid'):
            home = commands.group(name='home', case_insensitive=case_insensitive)(callback)

    @kind(name='Command' if kind in (commands.command, commands.group) else 'command', aliases=['Old', 'other'])
    async def command(ctx):
        ...

    @kind(name='taken')
    async def taken(ctx):
        ...

    home.add_command(taken)
    home.add_command(command)
    command.update(aliases=['new', 'taken'])
    assert home.remove_command('other') is command  # only this alias
    assert home.get_command('Old') is home.get_command(command.name) is command
    assert home.remove_command(command.name) is command
    assert home.commands == {taken}
    assert home.remove_command('Old') is None


def test_removing_a_command_whose_old_name_became_an_alias():
    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None)

    @bot.hybrid_command(name='old', aliases=['short'])
    async def command(ctx):
        ...

    command.update(name='new', aliases=['old'])
    assert bot.remove_command('old') is command
    assert not bot.all_commands and not bot.tree.get_commands()
    bot.add_command(command)
    assert set(bot.all_commands) == {'new', 'old'}
    assert bot.remove_command('old') is command  # now it is an alias
    assert set(bot.all_commands) == {'new'}
    assert bot.tree.get_command('new')


@pytest.mark.parametrize('place', ['bot', 'group', 'hybrid group'])
@pytest.mark.parametrize('case_insensitive', [False, True])
@pytest.mark.parametrize('name', ['old', 'short', 'other'])
def test_removing_a_command_that_swapped_its_name_and_an_alias(place, case_insensitive, name):
    """Both the name that it was added with and the one that it has now are its name. The third one is an alias."""

    async def callback(ctx):
        ...

    if place == 'bot':
        home = commands.Bot(
            '!', intents=discord.Intents.none(), help_command=None, case_insensitive=case_insensitive
        )
    elif place == 'group':
        home = commands.group(name='home', case_insensitive=case_insensitive)(callback)
    else:
        home = commands.hybrid_group(name='home', case_insensitive=case_insensitive)(callback)
    command = commands.hybrid_command(name='old', aliases=['short', 'other'])(callback)
    slash = {'bot': lambda: home.tree, 'group': lambda: None, 'hybrid group': lambda: home.app_command}[place]()
    home.add_command(command)
    command.update(name='short', aliases=['old'])
    assert set(home.all_commands) == {'old', 'short', 'other'}
    assert home.remove_command(name.upper() if case_insensitive else name) is command
    assert set(home.all_commands) == ({'old', 'short'} if name == 'other' else set())
    if slash:
        assert bool(slash.get_command('old')) == (name == 'other')


def test_removing_a_command_leaves_an_alias_that_another_command_got_later():
    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None)

    @bot.command(aliases=['short'])
    async def command(ctx):
        ...

    @commands.command(name='short')
    async def other(ctx):
        ...

    bot.remove_command('short')
    bot.add_command(other)
    assert bot.remove_command('command') is command
    assert bot.all_commands == {'short': other}


def test_removing_a_command_that_a_bot_put_into_all_commands_itself():
    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None)

    @commands.command(aliases=['short'])
    async def command(ctx):
        ...

    bot.all_commands.update(command=command, short=command)
    assert bot.remove_command('command') is command
    assert not bot.all_commands


@pytest.mark.parametrize('make_group', [commands.group, commands.hybrid_group])
def test_removing_a_command_takes_away_old_aliases_after_an_update_of_its_group(make_group):
    @make_group()
    async def group(ctx):
        ...

    @group.command(aliases=['old'])
    async def child(ctx):
        ...

    child.update(aliases=['new'])
    group.update(help='new')
    assert set(group.all_commands) == {'child', 'old'}
    group.remove_command('child')
    assert not group.all_commands


@pytest.mark.parametrize('kind', KINDS)
def test_update_keeps_earlier_updates(kind):
    @kind(name='command', help='help', usage='usage')
    async def command(ctx):
        ...

    command.update(help='new', hidden=True)
    command.update(brief='new')
    command.update(usage=None)
    assert (command.help, command.hidden, command.brief, command.usage) == ('new', True, 'new', None)
    copy = command.copy()
    assert (copy.help, copy.hidden, copy.brief, copy.usage) == ('new', True, 'new', None)
    copy.update(hidden=False)
    command.update()
    assert command.hidden and not copy.hidden


@pytest.mark.parametrize('kind', KINDS)
def test_update_does_not_bring_back_a_refused_one(kind):
    @kind()
    async def command(ctx):
        ...

    with pytest.raises(TypeError):
        command.update(hidden=True, cooldown='not a cooldown')
    command.update(help='new')
    assert not command.hidden


def test_second_update_keeps_a_new_name_and_new_guilds_of_a_group():
    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None)

    @bot.hybrid_group(name='old', fallback='get', case_insensitive=True)
    async def group(ctx):
        ...

    @group.command()
    async def child(ctx):
        ...

    group.update(name='new', guild_ids=[10], fallback='show', case_insensitive=False)
    group.update(description='text')
    assert bot.remove_command('old') is group
    bot.add_command(group)
    (slash,) = bot.tree.get_commands(guild=discord.Object(10))
    assert (slash.name, slash.description) == ('new', 'text')
    assert {command.name for command in slash.commands} == {'show', 'child'}
    assert group.get_command('CHILD') is None
    assert not bot.tree.get_commands()


def test_second_update_keeps_the_slash_command_off():
    @commands.hybrid_command()
    async def command(ctx):
        ...

    command.update(with_app_command=False)
    command.update(help='new')
    assert command.app_command is None


@pytest.mark.asyncio
async def test_updates_of_a_cog_class_are_in_its_instances():
    class Tags(commands.Cog):
        @commands.hybrid_group(fallback='get')
        async def tag(self, ctx):
            ...

        @tag.command(aliases=['plus'])
        async def add(self, ctx):
            ...

        @tag.group(fallback='show')
        async def sub(self, ctx):
            ...

        @sub.command()
        async def leaf(self, ctx):
            ...

        @commands.hybrid_command()
        async def alone(self, ctx):
            ...

    old = Tags()
    others = {old.sub.app_command, Tags.sub.app_command}
    Tags.add.update(name=app_commands.locale_str('create'), aliases=['make'], description='Creates')
    Tags.leaf.update(name=app_commands.locale_str('deep'))
    Tags.tag.update(name='label', description='Labels')
    Tags.alone.update(name='single')
    for _ in range(2):  # the second instance must not get anything from the first one
        bot, cog = commands.Bot('!', intents=discord.Intents.none(), help_command=None), Tags()
        await bot.add_cog(cog)
        assert set(bot.all_commands) == {'label', 'single'}
        assert set(cog.tag.all_commands) == {'create', 'make', 'sub'}
        label, single = sorted(bot.tree.get_commands(), key=lambda command: command.name)
        assert (label.name, label.description, single.name) == ('label', 'Labels', 'single')
        sub = cog.sub.app_command
        assert {child.name: child.wrapped for child in label.commands} == {'get': cog.tag, 'create': cog.add, 'sub': cog.sub}
        assert {child.name: child.wrapped for child in sub.commands} == {'show': cog.sub, 'deep': cog.leaf}
        assert {child.binding for child in label.walk_commands() if child is not sub} == {cog}
        for command in (cog.add, cog.sub, cog.leaf):
            slash = command.app_command
            assert slash is slash.parent.get_command(command.name) and slash.parent is command.parent.app_command
        assert [command.app_command._locale_name.message for command in (cog.add, cog.leaf)] == ['create', 'deep']
        assert cog.add.app_command.description == 'Creates'
        assert sub not in others
        others.add(sub)
    assert set(old.tag.all_commands) == {'add', 'plus', 'sub'}
    for group in (old.tag, Tags.tag):  # in the class until it is added again
        assert {child.name for child in group.app_command.walk_commands()} == {'get', 'add', 'sub', 'show', 'leaf'}


@pytest.mark.parametrize('ending', [None, '-DE'], ids=['str', 'locale_str'])
@pytest.mark.asyncio
async def test_new_names_in_a_cog_class_are_translated(ending):
    """A subcommand that wasn't renamed is translated, too."""

    class Tags(commands.Cog):
        @commands.hybrid_group(fallback='get')
        async def tag(self, ctx):
            ...

        @tag.command()
        async def add(self, ctx):
            ...

        @tag.group(fallback='show')
        async def sub(self, ctx):
            ...

        @sub.command()
        async def leaf(self, ctx):
            ...

        @sub.command()
        async def other(self, ctx):
            ...

    def new(name):
        return name if ending is None else app_commands.locale_str(name, ending=ending)

    Tags.tag.update(name=new('label'))
    Tags.add.update(name=new('create'))
    Tags.sub.update(name=new('under'), fallback=new('print'))
    Tags.leaf.update(name=new('deep'))
    renamed = ['label', 'label create', 'label under', 'label under print', 'label under deep']
    expected = {path: path.split()[-1] + (ending or '-de') for path in renamed}
    for _ in range(2):
        bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None)
        await bot.add_cog(Tags())
        names = german_names(await translated(bot, 'label'))
        assert names == {**expected, 'label get': 'get-de', 'label under other': 'other-de'}


@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('created, now', [({}, False), ({'enabled': False}, True)])
def test_update_keeps_enabled(kind, created, now):
    @kind(**created)
    async def command(ctx):
        ...

    command.enabled = now
    command.update(help='new')
    command.update(help='newer')
    assert command.enabled is now
    command.update(enabled=not now)
    assert command.enabled is not now
    command.update(help='newest')
    assert command.enabled is not now


@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('created', [{}, {'extras': {'created': 1}}])
def test_update_keeps_extras(kind, created):
    @kind(**created)
    async def command(ctx):
        ...

    command.extras = extras = {'later': 2}
    command.update(help='new')
    assert command.extras is extras
    command.extras['more'] = 3
    command.update(extras=dict(command.extras, last=4))
    assert command.extras == {'later': 2, 'more': 3, 'last': 4}
    command.update(help='newer')
    assert command.extras == {'later': 2, 'more': 3, 'last': 4}


def add_hybrid_to(place, **kwargs):
    """A hybrid command in a bot, and a function that returns what the command tree has for it under a name."""

    async def work(ctx):
        ...

    async def work_in_cog(self, ctx):
        ...

    work_in_cog.__qualname__ = 'Home.work'
    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=None)
    if place in ('bot', 'group'):
        home = bot if place == 'bot' else bot.hybrid_group(name='home')(work)
        command = home.hybrid_command(**kwargs)(work) if home is bot else home.command(**kwargs)(work)
    else:
        kind = commands.GroupCog if place == 'group cog' else commands.Cog
        cog = type('Home', (kind,), {'work': commands.hybrid_command(**kwargs)(work_in_cog)}, name='home')()
        asyncio.run(bot.add_cog(cog))
        (command,) = cog.get_commands()
    slash = bot.tree if place in ('bot', 'cog') else bot.tree.get_command('home')
    return bot if place != 'group' else home, command, slash.get_command


PLACES = ['bot', 'group', 'cog', 'group cog']


@pytest.mark.parametrize('place', PLACES)
def test_update_changes_the_slash_command_that_the_bot_has(place):
    _, command, in_tree = add_hybrid_to(place, name='work', description='old')
    slash = in_tree('work')
    full_name = slash.qualified_name
    command.update(description='new')
    assert command.app_command is in_tree('work') is slash
    assert (slash.description, slash.binding, slash.qualified_name) == ('new', command.cog, full_name)
    command.update(help='only for the text command')
    assert slash.description == 'new'


@pytest.mark.parametrize('place', ['bot', 'group', 'cog'])
def test_renamed_hybrid_command_keeps_its_old_name_until_it_is_added_again(place):
    old, new = app_commands.locale_str('old'), app_commands.locale_str('new')
    home, command, in_tree = add_hybrid_to(place, name=old, description='old')
    command.update(name=new, description='new')
    command.update(help='new')
    assert home.get_command('old') is command and home.get_command('new') is None
    assert in_tree('old') is command.app_command and in_tree('new') is None
    assert (command.name, command.app_command.name, command.app_command.description) == ('new', 'old', 'new')
    assert command.app_command._locale_name.message == 'old'  # this is what a translator gets
    assert home.remove_command('old') is command
    assert in_tree('old') is None
    home.add_command(command)
    assert home.get_command('new') is command and home.get_command('old') is None
    assert in_tree('new') is command.app_command and in_tree('old') is None
    assert command.app_command._locale_name.message == 'new'
    command.update(name='old')
    command.update(name='new')
    assert command.app_command is in_tree('new') and not command._new_name_waits


def test_renamed_hybrid_command_leaves_a_copy_for_a_guild_alone():
    bot, command, in_tree = add_hybrid_to('bot', name='old')
    guild = discord.Object(10)
    bot.tree.copy_global_to(guild=guild)
    command.update(name='new')
    bot.tree.remove_command('old')
    bot.all_commands.clear()
    bot.add_command(command)
    assert in_tree('new') is command.app_command
    assert bot.tree.get_command('old', guild=guild).name == 'old'


def test_hybrid_command_that_was_never_added_gets_its_new_name_at_once():
    @commands.hybrid_command(name=app_commands.locale_str('old'), description=app_commands.locale_str('old'))
    async def command(ctx):
        ...

    command.update(name=app_commands.locale_str('new'), description=app_commands.locale_str('text'))
    slash = command.app_command
    assert (slash.name, slash._locale_name.message) == ('new', 'new')
    assert (slash.description, slash._locale_description.message) == ('text', 'text')


@pytest.mark.parametrize('place', PLACES)
def test_update_keeps_what_was_set_on_a_slash_command(place):
    _, command, in_tree = add_hybrid_to(place, name='work')
    slash = in_tree('work')

    async def on_error(interaction, error):
        ...

    slash.add_check(refuse)
    slash.default_permissions = discord.Permissions(8)
    slash.extras['key'] = 'value'
    slash.on_error = on_error
    command.update(description='new')
    now = in_tree('work')
    assert (now.checks, now.default_permissions.value, now.extras, now.on_error) == ([refuse], 8, {'key': 'value'}, on_error)


def test_copy_of_a_renamed_hybrid_command_has_the_new_name():
    bot, command, in_tree = add_hybrid_to('bot', name=app_commands.locale_str('old'))
    command.update(name=app_commands.locale_str('new'), description='new')
    copy = command.copy()
    assert (copy.name, copy.app_command.name, copy.app_command._locale_name.message) == ('new', 'new', 'new')
    assert (copy.app_command.description, copy.app_command.wrapped) == ('new', copy)
    assert in_tree('old') is command.app_command and command.app_command.name == 'old'


@pytest.mark.parametrize('new', ['new', app_commands.locale_str('new', ending='-DE')], ids=['str', 'locale_str'])
@pytest.mark.parametrize('place', ['bot', 'group', 'cog', 'nowhere'])
def test_new_name_of_a_hybrid_command_is_translated(place, new):
    """Also in a copy, which doesn't wait for the new name."""

    def names(command):
        tree = commands.Bot('!', intents=discord.Intents.none()).tree
        return german_names(asyncio.run(command.app_command.get_translated_payload(tree, Ending())))

    expected = {'new': 'new-de' if isinstance(new, str) else 'new-DE'}
    home, command, in_tree = add_hybrid_to('bot' if place == 'nowhere' else place, name='old')
    if place == 'nowhere':
        command = command.copy()
        command.update(name=new)
    else:
        command.update(name=new)
        assert names(command) == {'old': 'old-de'}
        assert names(command.copy()) == expected
        home.remove_command('old')
        home.add_command(command)
        assert in_tree('new') is command.app_command
    assert names(command) == names(command.copy()) == expected
