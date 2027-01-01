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

import itertools

import discord
import pytest
from discord import app_commands
from discord.app_commands import locale_str
from discord.ext import commands


class Flags(commands.FlagConverter):
    count: int = commands.flag(name='x')


def make(below=None, above=None):
    """A command with the parameters a, b and c, renamed below and above the command decorator."""

    async def callback(interaction: discord.Interaction, a: int, b: int, c: int): ...

    if below:
        callback = app_commands.rename(**below)(callback)
    command = app_commands.command(name='test')(callback)
    return app_commands.rename(**above)(command) if above else command


def sent_names(command):
    """The names that Discord gets."""
    return [
        option['name']
        for option in command.to_dict(app_commands.CommandTree(discord.Client(intents=discord.Intents.none())))['options']
    ]


@pytest.mark.parametrize('where', ['below', 'above'])
@pytest.mark.parametrize(
    'renames',
    [
        pytest.param({'a': 'x', 'b': 'x'}, id='two-new-names'),
        pytest.param({'a': 'b'}, id='name-of-a-later-parameter'),
        pytest.param({'c': 'b'}, id='name-of-an-earlier-parameter'),
        pytest.param({'a': locale_str('x'), 'b': 'x'}, id='locale-str-and-str'),
        pytest.param({'a': locale_str('x', key=1), 'b': locale_str('x', key=2)}, id='two-locale-strs'),
    ],
)
def test_duplicate_names_are_refused(where, renames):
    with pytest.raises(ValueError, match='are both named'):
        make(**{where: renames})


def test_duplicate_names_from_both_sides_of_the_command_decorator_are_refused():
    with pytest.raises(ValueError, match="parameters 'a' and 'b' are both named 'x'"):
        make(below={'a': 'x'}, above={'b': 'x'})


@pytest.mark.parametrize(
    ('below', 'above', 'expected'),
    [
        pytest.param({'a': 'b', 'b': 'a'}, None, ['b', 'a', 'c'], id='swap-below'),
        pytest.param(None, {'a': 'b', 'b': 'a'}, ['b', 'a', 'c'], id='swap-above'),
        pytest.param({'a': 'a'}, None, ['a', 'b', 'c'], id='own-name'),
        pytest.param({'a': 'x'}, {'b': 'a'}, ['x', 'a', 'c'], id='name-that-became-free'),
        pytest.param({'a': 'x'}, {'a': 'y', 'b': 'x'}, ['y', 'x', 'c'], id='new-name-that-became-free'),
        pytest.param({'a': 'x'}, {'a': 'x'}, ['x', 'b', 'c'], id='same-again'),
    ],
)
def test_names_that_are_free_are_accepted(below, above, expected):
    assert sent_names(make(below, above)) == expected


@pytest.mark.parametrize(
    'renames',
    [
        pytest.param({'a': 'y', 'b': 'c'}, id='duplicate'),
        pytest.param({'a': 'y', 'b': 'Not Valid'}, id='invalid'),
        pytest.param({'a': 'y', 'b': locale_str('Not Valid')}, id='invalid-locale-str'),
        pytest.param({'a': 'y', 'unknown': 'z'}, id='unknown-parameter'),
    ],
)
def test_a_refused_rename_changes_nothing(renames):
    command = make(below={'a': 'x'})

    with pytest.raises(ValueError):
        app_commands.rename(**renames)(command)

    assert sent_names(command) == ['x', 'b', 'c']


def test_one_rename_decorator_works_on_several_commands():
    rename = app_commands.rename(a='x')

    assert [sent_names(rename(make())) for _ in range(2)] == [['x', 'b', 'c']] * 2


def test_one_rename_decorator_works_on_several_functions():
    rename = app_commands.rename(a='x')

    async def first(interaction: discord.Interaction, a: int, b: int): ...

    async def second(interaction: discord.Interaction, a: int, b: int, c: int): ...

    first = app_commands.command()(app_commands.rename(b='y')(rename(first)))
    second = app_commands.command()(app_commands.rename(c='y')(rename(second)))

    assert sent_names(first) == ['x', 'y']
    assert sent_names(second) == ['x', 'b', 'y']


def test_a_swap_in_two_steps_is_refused_above_the_command_decorator():
    command = make()

    with pytest.raises(ValueError, match='are both named'):
        app_commands.rename(b='a')(command)
    assert sent_names(app_commands.rename(a='b', b='a')(command)) == ['b', 'a', 'c']


def test_flag_with_the_name_of_a_parameter_is_refused():
    async def same(ctx: commands.Context, x: int, *, flags: Flags): ...

    async def renamed(ctx: commands.Context, a: int, *, flags: Flags): ...

    with pytest.raises(ValueError, match="'count' are both named 'x'"):
        commands.hybrid_command()(same)
    with pytest.raises(ValueError, match="'count' are both named 'x'"):
        commands.hybrid_command()(app_commands.rename(a='x')(renamed))

    command = commands.hybrid_command()(app_commands.rename(a='y')(renamed))
    assert [parameter.display_name for parameter in command.app_command.parameters] == ['y', 'x']


def test_duplicate_names_of_a_hybrid_command_are_refused():
    with pytest.raises(ValueError, match='are both named'):

        @commands.hybrid_command()
        @app_commands.rename(a='x', b='x')
        async def hybrid(ctx: commands.Context, a: int, b: int): ...


def test_every_pair_of_renames():
    """Compares every way to rename below and above the decorator with the plain rule: the last name counts."""
    choices = [None, 'a', 'b', 'c', 'x']
    ways = [{k: v for k, v in zip('abc', names) if v} for names in itertools.product(choices, repeat=3)]
    refused = accepted = 0

    for below in ways:
        middle = [below.get(name, name) for name in 'abc']
        if len(set(middle)) != 3:
            with pytest.raises(ValueError):
                make(below)
            refused += 1
            continue

        for above in ways:
            final = [above.get(name, old) for name, old in zip('abc', middle)]
            if len(set(final)) == 3:
                assert sent_names(make(below, above)) == final
                accepted += 1
            else:
                with pytest.raises(ValueError):
                    make(below, above)
                refused += 1

    assert accepted and refused
