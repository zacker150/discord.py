"""The checks of a single command: each one that it had when they began runs, whatever happens to the list meanwhile."""

from __future__ import annotations

import contextlib

import pytest

import discord
from discord import app_commands
from discord.ext import commands

from extension_files import gates  # noqa: F401
from fakes.clock import settle, wall
from limits_application import BOT, GUILD, Application, World

pytestmark = pytest.mark.asyncio

NAMES = ('first', 'second', 'third')


@contextlib.asynccontextmanager
async def connected():
    """A bot that gets messages and interactions. Errors of commands are not printed."""

    class Tree(app_commands.CommandTree):
        async def on_error(self, interaction, error):
            pass

    class Bot(commands.Bot):
        async def on_command_error(self, ctx, error):
            pass

    world = World()
    app = Application(Bot(tree_cls=Tree, **BOT), 900, world)
    with wall(world.local):
        async with app.connected(memory=True):
            yield app


class Target:
    """A command of one kind. `checks` is the list that the library goes through, and use() lets a user use the command."""

    def __init__(self, app, kind, log):
        self.app, self.kind = app, kind
        bot = app.bot

        async def body(source):
            log.append('body')

        async def menu(interaction, user: discord.Member):
            log.append('body')

        async def suggest(interaction, current):
            log.append('body')
            return []

        async def search(interaction, text: str): ...

        if kind == 'text':
            owner = commands.Command(body, name='use')
            bot.add_command(owner)
        elif kind.startswith('hybrid'):
            owner = commands.hybrid_command(name='use')(body)
            bot.add_command(owner)
            owner = owner.app_command if kind == 'hybrid, app checks' else owner
        elif kind == 'slash':
            owner = app_commands.Command(name='use', description='-', callback=slash(body))
            bot.tree.add_command(owner)
        elif kind == 'context menu':
            owner = app_commands.ContextMenu(name='use', callback=menu)
            bot.tree.add_command(owner)
        else:
            search = app_commands.autocomplete(text=suggest)(search)
            bot.tree.add_command(app_commands.Command(name='use', description='-', callback=search))
            owner = None
        if owner is None:  # the function has the list, and only a decorator for it
            app_commands.check(lambda _: True)(suggest)
            self.checks = suggest.__discord_app_commands_checks__
            self.checks.clear()
            self.add, self.remove = lambda check: app_commands.check(check)(suggest), self.checks.remove
        else:
            self.checks, self.add, self.remove = owner.checks, owner.add_check, owner.remove_check
        app.register()

    def use(self):
        app = self.app
        if self.kind in ('text', 'hybrid, text'):
            app.message('!use', 1)
        elif self.kind == 'autocomplete':
            command = app.registered()['use']
            option = {'name': 'text', 'type': 3, 'value': 'x', 'focused': True}
            data = {'id': command['id'], 'name': 'use', 'type': 1, 'options': [option]}
            channel = app.channels[0]
            event = app.api.deliver(app.world.now, kind=4, data=data, channel_id=channel['id'], guild_id=GUILD)
            app.dispatch('INTERACTION_CREATE', dict(event, channel={**channel, 'permissions': '0'}))
        else:
            app.slash('use', 1, target=2 if self.kind == 'context menu' else None)


def slash(body):
    async def callback(interaction: discord.Interaction):
        await body(interaction)

    return callback


KINDS = ['text', 'hybrid, text', 'hybrid, slash', 'hybrid, app checks', 'slash', 'context menu', 'autocomplete']


@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('change', ['remove first', 'remove second', 'remove third', 'replace second', 'add'])
@pytest.mark.parametrize('moment', NAMES)
async def test_change_of_the_checks_while_they_run(gates, moment, change, kind):
    """A use needs all checks that were there when they began, and no others. The next use needs those that are left."""
    log = []

    def check(name):
        async def predicate(source):
            log.append(name)
            if name in gates.hold:
                await gates.wait(name)
            return True

        return predicate

    async with connected() as app:
        target = Target(app, kind, log)
        checks = {name: check(name) for name in NAMES}
        for predicate in checks.values():
            target.add(predicate)
        gates.hold = {moment}
        target.use()
        await gates.until(moment)
        what, _, name = change.partition(' ')
        left = list(NAMES)
        if name:
            target.remove(checks[name])
            left.remove(name)
        if what != 'remove':
            target.add(check('new'))
            left.append('new')
        gates.hold = set()
        gates.release(moment)
        await settle()
        assert log == [*NAMES, 'body']

        log.clear()
        target.use()
        await settle()
        assert log == [*left, 'body']


@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('waits', [False, True], ids=['plain function', 'coroutine'])
async def test_check_that_removes_itself_skips_no_other(waits, kind):
    """Nobody else has to do anything at the same moment for this. The skipped check could be the one for permissions."""
    log = []
    async with connected() as app:
        target = Target(app, kind, log)

        def once(source):
            log.append('once')
            target.remove(added)
            return True

        async def once_as_coroutine(source):
            return once(source)

        def refuses(source):
            log.append('refuses')
            return False

        added = once_as_coroutine if waits else once
        target.add(added)
        target.add(refuses)
        target.use()
        await settle()
        assert log == ['once', 'refuses']
        assert target.checks == [refuses]
