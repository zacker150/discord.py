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

from unittest.mock import Mock

import discord
from discord.ext import commands
from discord.ext.commands.view import StringView
import pytest


def make_context(text: str = '') -> commands.Context:
    bot = commands.Bot('!', intents=discord.Intents.none())
    return commands.Context(message=Mock(), bot=bot, view=StringView(text), prefix='!', invoked_with='test')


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


@pytest.mark.parametrize('kind', [commands.command, commands.group])
@pytest.mark.asyncio
async def test_update_keeps_hooks(kind):
    calls = []

    @kind()
    async def test(ctx):
        calls.append('callback')

    @test.before_invoke
    async def before(ctx):
        calls.append('before')

    @test.after_invoke
    async def after(ctx):
        calls.append('after')

    test.update(help='new')
    await test.invoke(make_context())
    assert calls == ['before', 'callback', 'after']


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
