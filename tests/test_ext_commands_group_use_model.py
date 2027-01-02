"""Replays random behaviors of GroupUse.tla in specs/command-concurrency with the library, and compares after each step.

use_traces.py there makes them with TLC. A behavior says what happens next, such as "the extension is unloaded" or "the use
goes on", and what can be seen then: where the use is, which callbacks ran, and what the bot and the groups have.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib

import pytest
from discord.ext import commands

from extension_files import ext, finish, gates  # noqa: F401
from fakes.clock import settle
from test_ext_commands_help import ONE, logged_in

FILE = pathlib.Path(__file__).parents[1] / 'specs' / 'command-concurrency' / 'use_traces.txt'
# Another file can have more behaviors than the one in the repository
TRACES = pathlib.Path(os.environ.get('GROUP_USE_TRACES', FILE)).read_text().splitlines()
PARTS = 8

SOURCE = """
VERSION = '{version}'

@commands.group(invoke_without_command={alone[0]})
async def root(ctx):
    await gates.callback(ctx, VERSION, 1)

@commands.group(invoke_without_command={alone[1]})
async def sub(ctx):
    await gates.callback(ctx, VERSION, 2)

@commands.command()
async def leaf(ctx):
    await gates.callback(ctx, VERSION, 3)

if {has[0]}:
    root.add_command(sub)
if {has[1]}:
    sub.add_command(leaf)

async def setup(bot):
    await gates.setup(VERSION)
    bot.add_command(root)
"""


class World:
    def __init__(self, gates, ext, number, kinds, has):
        self.ext = ext
        self.gates = gates
        gates.callback, gates.setup = self.callback, self.setup
        # Code that runs before the callback waits in a check or in a hook
        self.hook = bool(number % 2)
        self.words = {'alone': [kind == 'alone' for kind in kinds], 'has': [what == 'own' for what in has]}
        self.place, self.gate, self.reload_gate = 'none', None, None
        self.found = None
        self.ran = []
        self.events = []
        self.failures = number // 2  # every second one is a CommandError

    async def start(self):
        self.bot = bot = await logged_in()
        bot.check_once(lambda ctx: self.wait('once'))
        bot.check(lambda ctx: self.before(ctx, hook=False))

        @bot.before_invoke
        async def before(ctx):
            await self.before(ctx, hook=True)

        @bot.after_invoke
        async def after(ctx):
            await self.wait(f'after {self.ran[-1]}')

        dispatch = bot.dispatch

        def note(event, *args):
            if event in ('command_completion', 'command_error'):
                self.events.append(event.removeprefix('command_'))
            dispatch(event, *args)

        bot.dispatch = note
        self.ext('ext_use.py', SOURCE.format(version='old', **self.words))
        await bot.load_extension('ext_use')
        module = bot.extensions['ext_use']
        self.commands = [module.root, module.sub, module.leaf]
        # Others with the same names, in root and in sub
        for number, name in ((4, 'sub'), (5, 'leaf')):

            @commands.command(name=name)
            async def other(ctx, *, rest='', number=number):
                await self.callback(ctx, 'old', number)

            self.commands.append(other)

    async def wait(self, place):
        self.place = place
        self.gate = asyncio.get_running_loop().create_future()
        await self.gate
        return True

    async def before(self, ctx, *, hook):
        return hook != self.hook or await self.wait(f'prepare {self.commands.index(ctx.command) + 1}')

    async def callback(self, ctx, version, number):
        assert version == 'old', 'another version of the command runs'
        assert ctx.command is self.commands[number - 1]
        self.ran.append(number)
        self.found = 0 if ctx.invoked_subcommand is None else self.commands.index(ctx.invoked_subcommand) + 1
        try:
            await self.wait(f'body {number}')
        finally:
            self.found = None

    async def setup(self, version):
        if version == 'new':
            self.reload_gate = asyncio.get_running_loop().create_future()
            await self.reload_gate

    async def use(self):
        out = 'returned'
        try:
            await self.bot.use(ONE, '!root sub leaf')
        except asyncio.CancelledError:
            out = 'cancelled'
        assert len(self.events) <= 1
        self.place = f'{out} {self.events[0] if self.events else "-"}'

    async def step(self, what, group=None, sub='own'):
        bot = self.bot
        if what == 'message':
            self.task = asyncio.create_task(self.use())
        elif what == 'go on':
            self.gate.set_result(None)
        elif what == 'fail':
            self.failures += 1
            # Only errors of a callback may be of any type. The others go to on_error if they are not a CommandError
            own = self.failures % 2 or not self.place.startswith('body')
            self.gate.set_exception(commands.CommandError('failed') if own else ValueError('failed'))
        elif what == 'cancel':
            self.task.cancel()
        elif what == 'unload':
            await bot.unload_extension('ext_use')
        elif what == 'reload':
            self.ext('ext_use.py', SOURCE.format(version='new', **self.words))
            self.reload = asyncio.create_task(bot.reload_extension('ext_use'))
        elif what == 'reload ends':
            self.reload_gate.set_result(None)
            await finish(self.reload)
        elif what == 'reload fails':
            self.reload_gate.set_exception(ValueError())
            with pytest.raises(commands.ExtensionFailed):
                await finish(self.reload)
        elif what == 'add':
            self.commands[group - 1].add_command(self.commands[group if sub == 'own' else group + 2])
        else:
            self.commands[group - 1].remove_command(self.commands[group].name)
        await settle()

    def view(self):
        root = self.bot.get_command('root')
        if root is not None:
            root = 'old' if root is self.commands[0] else 'new'
        found = [self.commands[n - 1].all_commands.get(self.commands[n].name) for n in (1, 2)]
        has = ['-' if sub is None else 'own' if sub is self.commands[n] else 'other' for n, sub in enumerate(found, 1)]
        return [self.place, self.found, self.ran, root, has]

    async def end(self):
        for task in (getattr(self, 'task', None), getattr(self, 'reload', None)):
            # An after hook of a cancelled callback waits too, and a group whose cancellation is lost goes on
            while task is not None and not task.done():
                task.cancel()
                await settle()


@pytest.mark.parametrize('part', range(PARTS))
@pytest.mark.asyncio
async def test_library_does_what_the_model_does(gates, ext, part):
    for number, line in list(enumerate(TRACES))[part::PARTS]:
        kinds, has, steps = json.loads(line)
        world = World(gates, ext, number, kinds, has)
        await world.start()
        done = []
        try:
            for what, expected in steps:
                done.append(what)
                await world.step(*what)
                assert world.view() == expected, f'behavior {number + 1}, {kinds} {has}, after {done}'
        finally:
            await world.end()
        if world.bot.extensions:
            await world.bot.unload_extension('ext_use')


def test_behaviors_have_every_step():
    """So that none is missing if the file is made again."""
    steps = {(what[0], expected[0].split()[0]) for line in TRACES for what, expected in json.loads(line)[2]}
    happened = {what for what, _ in steps}
    assert happened == {
        'message', 'go on', 'fail', 'cancel', 'unload', 'reload', 'reload ends', 'reload fails', 'add', 'remove',
    }  # fmt: skip
    # Each change comes while the use is at each place
    for what in ('unload', 'reload', 'reload ends', 'reload fails', 'add', 'remove'):
        assert {at for w, at in steps if w == what} >= {'once', 'prepare', 'body', 'after'}
