"""What the tests of extensions and cogs share: extension files, gates that their code waits at, and what a bot has.

Nothing is faked. A Bot needs no network until it logs in.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
import textwrap
import types

import pytest

import discord
from discord import app_commands
from discord.ext import commands

GUILD = discord.Object(id=1)


def finish(awaitable):
    """Nothing may wait forever, not even in a broken library."""
    return asyncio.wait_for(awaitable, 5)


class Gates:
    """The test decides when code that waits at a gate goes on. So the order of events is always the same."""

    def __init__(self):
        self.log = []  # what happened, also each arrival at a gate
        self.hold = set()  # the hooks that have to wait, if the extension asks for that
        self.fail = set()  # what has to fail
        self.calls = 0
        self._arrived = {}
        self._open = {}
        self._any_arrival = asyncio.Event()

    async def wait(self, name):
        """Wait here until the test calls release(name)."""
        self.log.append(name)
        self._arrived.setdefault(name, asyncio.Event()).set()
        self._any_arrival.set()
        await finish(self._open.setdefault(name, asyncio.Event()).wait())

    async def until(self, name):
        """Until somebody has arrived at a gate."""
        await finish(self._arrived.setdefault(name, asyncio.Event()).wait())

    def release(self, name):
        self._open.setdefault(name, asyncio.Event()).set()

    def close(self, name):
        """Those who wait at this gate can go. The next ones have to wait again."""
        self.release(name)
        del self._open[name], self._arrived[name]

    async def start(self, awaitable):
        """Run something in a task until it ends or arrives at a gate."""
        self._any_arrival.clear()
        task = asyncio.ensure_future(awaitable)
        arrival = asyncio.ensure_future(self._any_arrival.wait())
        await asyncio.wait({task, arrival}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
        arrival.cancel()
        return task


@pytest.fixture
def gates(monkeypatch):
    module = types.ModuleType('extension_gates')
    module.gates = Gates()
    monkeypatch.setitem(sys.modules, 'extension_gates', module)
    return module.gates


@pytest.fixture
def ext(tmp_path, monkeypatch, gates):
    """Writes the file of an extension. Its name has to start with ext_."""
    monkeypatch.syspath_prepend(str(tmp_path))
    # Python would not notice a file that changes twice within a second
    monkeypatch.setattr(sys, 'dont_write_bytecode', True)

    def write(path, source):
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        header = 'from discord import app_commands\nfrom discord.ext import commands\nfrom extension_gates import gates\n'
        file.write_text(header + textwrap.dedent(source))
        importlib.invalidate_caches()

    yield write
    for name in [name for name in sys.modules if name.startswith('ext_')]:
        del sys.modules[name]


def make_bot(cls=commands.Bot, **kwargs):
    return cls('!', intents=discord.Intents.none(), help_command=None, **kwargs)


@pytest.fixture
def bot():
    return make_bot()


def registered(bot, name=None):
    """Everything that a bot has, by kind, and the modules of an extension."""
    found = {
        'cogs': sorted(bot.cogs),
        'extensions': sorted(bot.extensions),
        'commands': sorted(bot.all_commands),
        'listeners': sorted(k for k, v in bot.extra_events.items() if v),
        'checks': len(bot._checks) + len(bot._check_once),
        'global slash commands': sorted(c.name for c in bot.tree.get_commands()),
        'guild slash commands': sorted(c.name for c in bot.tree.get_commands(guild=GUILD)),
        'modules': sorted(m for m in sys.modules if name and (m == name or m.startswith(name + '.'))),
    }
    return {k: v for k, v in found.items() if v}


def names(bot):
    """The names of the text commands and of the slash commands, with those inside of groups."""
    text = [command.qualified_name for command in bot.walk_commands()]
    return sorted(text), sorted(command.qualified_name for command in bot.tree.walk_commands())


async def outcome(awaitable):
    try:
        await finish(awaitable)
    except BaseException as e:
        return type(e).__name__
    return 'ok'


async def cancel(task):
    task.cancel()
    await asyncio.wait([task], timeout=5)
    assert task.cancelled(), task


async def slash_callback(interaction: discord.Interaction): ...


def slash_command(name):
    return app_commands.Command(name=name, description='...', callback=slash_callback)
