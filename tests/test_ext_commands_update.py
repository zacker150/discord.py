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

import discord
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
