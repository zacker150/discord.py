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

# Slash commands that a user runs, from the interaction on the gateway to the command and the error handler.

from functools import wraps
import time

import pytest

import discord
from discord import app_commands

from fake_views import CHANNEL, GUILD, World
from fakes.clock import fake_clock


def wrapper(func):
    @wraps(func)
    async def deco(*args, **kwargs):
        return await func(*args, **kwargs)

    return deco


class Tree(app_commands.CommandTree):
    """Has each command on its own and in a group. Records what they got and what went wrong."""

    def __init__(self, client):
        super().__init__(client)
        self.got, self.errors = [], []
        group = app_commands.Group(name='group', description='...')

        async def works(interaction: discord.Interaction, foo: str):
            self.got.append(foo)

        async def fails(interaction: discord.Interaction, foo: str):
            self.got.append(foo)
            raise TypeError

        for parent in (self, group):
            parent.command(name='works')(works)
            parent.command(name='fails')(fails)
            parent.command(name='wrapped-works')(wrapper(works))
            parent.command(name='wrapped-fails')(wrapper(fails))
        self.add_command(group)

    async def on_error(self, interaction, error):
        self.errors.append(error)


async def run_command(name, **options):
    """A user runs the command with these options, all of them strings. Returns the tree."""
    client = discord.Client(intents=discord.Intents(guilds=True), guild_ready_timeout=0)
    tree = Tree(client)
    given: list = [{'type': 3, 'name': key, 'value': value} for key, value in options.items()]
    name, _, sub = name.partition(' ')
    if sub:
        given = [{'type': 1, 'name': sub, 'options': given}]
    data = {'id': '5', 'type': 1, 'name': name, 'options': given}
    async with World(client).running() as d:
        await d.interact(d.api.deliver(time.time, data=data, guild_id=GUILD, channel_id=CHANNEL))
    return tree


COMMANDS = [prefix + name for prefix in ('', 'group ') for name in ('works', 'fails', 'wrapped-works', 'wrapped-fails')]


@pytest.mark.parametrize('name', COMMANDS)
@fake_clock(patch_datetime=True)
async def test_valid_command_invoke(name):
    tree = await run_command(name, foo='bar')
    assert tree.got == ['bar']
    if 'works' in name:
        assert tree.errors == []
    else:
        (error,) = tree.errors
        assert isinstance(error, app_commands.CommandInvokeError)
        assert isinstance(error.original, TypeError)


@pytest.mark.parametrize('name', COMMANDS)
@fake_clock(patch_datetime=True)
async def test_invalid_command_invoke(name):
    # The program has another version of the command than Discord.
    tree = await run_command(name, bar='bar')
    assert tree.got == []
    (error,) = tree.errors
    assert isinstance(error, app_commands.CommandSignatureMismatch)
