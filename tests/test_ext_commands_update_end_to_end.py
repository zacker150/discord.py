"""Command.update in bots that are logged in to the fake Discord of tests/fakes on 127.0.0.1.

The library's own websocket and HTTP code carries everything, so the slash commands are those that Discord got from sync().
"""

from __future__ import annotations

import asyncio

from discord.ext import commands
import pytest

from test_ext_commands_end_to_end import Bot, discord_with, text_and_slash


@text_and_slash
@pytest.mark.parametrize('where', ['before hook', 'callback', 'error handler'])
@pytest.mark.asyncio
async def test_hooks_run_when_a_command_updates_itself(kind, where):
    steps = []
    updating = False
    bot = Bot()

    def step(name):
        steps.append(name)
        if updating and name == where:
            work.update(help='new')

    @bot.hybrid_command()
    async def work(ctx):
        step('callback')
        if where == 'error handler':
            raise ValueError
        await ctx.send('done')

    @work.before_invoke
    async def before(ctx):
        step('before hook')

    @work.after_invoke
    async def after(ctx):
        step('after hook')

    @work.error
    async def on_error(ctx, error):
        step('error handler')

    async with discord_with(bot) as (discord,):
        uses = []
        failure = 'HybridCommandError 1' if kind == 'slash' else 'CommandInvokeError 1'
        answer = failure if where == 'error handler' else 'done'
        for updating in (False, True, False):
            steps.clear()
            discord.invoke(kind, 'work', 1)
            await discord.replied(answer)
            await discord.settled()
            uses.append(steps.copy())
        assert work.help == 'new'
    expected = ['before hook', 'callback', 'after hook', *(['error handler'] if where == 'error handler' else [])]
    assert uses == [expected] * 3


@text_and_slash
@pytest.mark.asyncio
async def test_hooks_of_two_instances_of_a_cog(kind):
    steps = []

    class Database(commands.Cog):
        def __init__(self, name):
            self.name = name

        @commands.hybrid_command()
        async def work(self, ctx):
            steps.append((self.name, 'callback'))
            await ctx.send('done')

        @work.before_invoke
        async def connect(self, ctx):
            steps.append((self.name, 'before'))

        @work.after_invoke
        async def close(self, ctx):
            steps.append((self.name, 'after'))

    cogs = {name: Database(name) for name in ('one', 'two')}
    bots = [Bot(), Bot()]
    for bot, cog in zip(bots, cogs.values()):
        await bot.add_cog(cog)
    async with discord_with(*bots) as discords:
        cogs['one'].work.update(help='new')
        for discord in discords:
            discord.invoke(kind, 'work', 1)
            await discord.replied('done')
            await discord.settled()
    assert cogs['two'].work.help is None
    assert steps == [(name, step) for name in cogs for step in ('before', 'callback', 'after')]


def slash_commands(discord) -> dict:
    """What Discord has: the description of each slash command, by its full name."""

    def walk(option, path=''):
        path += option['name']
        yield path, option['description']
        for child in option.get('options', ()):
            if child['type'] in (1, 2):
                yield from walk(child, path + ' ')

    return {path: text for command in discord.registered().values() for path, text in walk(command)}


@text_and_slash
@pytest.mark.parametrize('where', ['before hook', 'callback', 'error handler'])
@pytest.mark.asyncio
async def test_subcommands_work_when_a_group_updates_itself(kind, where):
    updating = False
    bot = Bot()

    def step(name):
        if updating and name == where:
            tag.update(description='new')

    @bot.hybrid_group(fallback='get', description='old')
    async def tag(ctx):
        step('callback')
        if where == 'error handler':
            raise ValueError
        await ctx.send('tag')

    @tag.before_invoke
    async def before(ctx):
        step('before hook')

    @tag.error
    async def on_error(ctx, error):
        step('error handler')

    @tag.command(description='-')
    async def add(ctx, text: str):
        await ctx.send(f'add {text}')

    async def use(discord, name, answer, **arguments):
        if kind == 'text':
            discord.message(' '.join([f'!{name}', *arguments.values()]), 1)
        else:
            discord.slash(name, 1, **arguments)
        await discord.replied(answer)

    failure = 'HybridCommandError 1' if kind == 'slash' else 'CommandInvokeError 1'
    answer = failure if where == 'error handler' else 'tag'
    name = 'tag' if kind == 'text' else 'tag get'
    async with discord_with(bot) as (discord,):
        for updating in (False, True, False):
            await use(discord, name, answer)
            await use(discord, 'tag add', 'add one', text='one')
        assert slash_commands(discord) == {'tag': 'old', 'tag get': 'old', 'tag add': '-'}

        @tag.command(description='-')
        async def remove(ctx):
            await ctx.send('remove')

        await bot.tree.sync()
        assert slash_commands(discord) == {'tag': 'new', 'tag get': 'new', 'tag add': '-', 'tag remove': '-'}
        await use(discord, name, answer)
        await use(discord, 'tag add', 'add two', text='two')
        await use(discord, 'tag remove', 'remove')


@text_and_slash
@pytest.mark.asyncio
async def test_a_group_is_updated_while_a_subcommand_runs(kind):
    gate = asyncio.Event()
    bot = Bot()

    @bot.hybrid_group(description='old')
    async def tag(ctx): ...

    @tag.command(description='-')
    async def add(ctx):
        await ctx.send('start')
        await gate.wait()
        await ctx.send(f'end of {ctx.command.qualified_name}')

    async with discord_with(bot) as (discord,):
        discord.invoke(kind, 'tag add', 1)
        await discord.replied('start')
        tag.update(description='new')
        discord.invoke(kind, 'tag add', 2)
        await discord.replied('start')
        gate.set()
        await discord.replied('end of tag add', 'end of tag add')


@text_and_slash
@pytest.mark.asyncio
async def test_groups_of_two_instances_of_a_cog(kind):
    class Tags(commands.Cog):
        def __init__(self, name):
            self.name = name

        @commands.hybrid_group(fallback='get', description='old')
        async def tag(self, ctx):
            await ctx.send(f'{self.name}: tag')

        @tag.command(description='-')
        async def add(self, ctx):
            await ctx.send(f'{self.name}: add')

    cogs = [Tags('one'), Tags('two')]
    bots = [Bot(), Bot()]
    for bot, cog in zip(bots, cogs):
        await bot.add_cog(cog)
    async with discord_with(*bots) as discords:
        cogs[0].tag.update(description='new')
        for bot, cog, discord, text in zip(bots, cogs, discords, ('new', 'old')):
            await bot.tree.sync()
            assert slash_commands(discord) == {'tag': text, 'tag get': text, 'tag add': '-'}
            discord.invoke(kind, 'tag' if kind == 'text' else 'tag get', 1)
            await discord.replied(f'{cog.name}: tag')
            discord.invoke(kind, 'tag add', 1)
            await discord.replied(f'{cog.name}: add')


@text_and_slash
@pytest.mark.asyncio
async def test_slash_command_keeps_its_checks_and_arguments(kind):
    """A hybrid command that is not a group gets a new slash half, but the one that Discord has still runs it."""
    bot = Bot()

    def not_two(ctx):
        return ctx.author.id != 2

    @bot.hybrid_command()
    @commands.check(not_two)
    async def work(ctx, text: str):
        await ctx.send(text)

    async def use(discord, user):
        if kind == 'text':
            discord.message('!work hello', user)
        else:
            discord.slash('work', user, text='hello')

    async with discord_with(bot) as (discord,):
        for help in ('one', 'two'):
            work.update(help=help)
            await use(discord, 1)
            await discord.replied('hello')
            await use(discord, 2)
            await discord.replied('CheckFailure 2')


@pytest.mark.parametrize(
    'kind, change, during_a_use',
    [
        ('command', {'with_app_command': False}, False),
        ('command', {'with_app_command': False}, True),
        ('command', {'description': 'new'}, False),
        ('command', {'description': 'new'}, True),
        ('group', {'fallback': None}, True),
        ('group', {'with_app_command': False}, False),
        ('group', {'with_app_command': False}, True),
    ],
)
@pytest.mark.asyncio
async def test_slash_use_of_an_updated_command(kind, change, during_a_use):
    """Discord has the slash command until the next sync, so people can still use it."""
    users = []
    bot = Bot()

    def slash_check(interaction):
        users.append(interaction.user.id)
        return interaction.user.id == 1

    def text_check(ctx):
        if during_a_use:
            command.update(**change)
        return True

    async def callback(ctx, text: str = 'nothing'):
        await ctx.send(text)

    if kind == 'group':
        command = bot.hybrid_group(name='work', fallback='get')(callback)
        slash = command.app_command.get_command('get')
    else:
        command = bot.hybrid_command(name='work')(callback)
        slash = command.app_command
    slash.add_check(slash_check)
    command.add_check(text_check)
    async with discord_with(bot) as (discord,):
        if not during_a_use:
            command.update(**change)
        discord.slash(slash.qualified_name, 1, text='hello')
        await discord.replied('hello')
        if not during_a_use:
            discord.slash(slash.qualified_name, 2, text='hello')
            await discord.replied('CheckFailure 2')
            assert users == [1, 2]


@pytest.mark.parametrize('kind', ['command', 'group'])
@pytest.mark.asyncio
async def test_checks_of_another_command_during_a_slash_use(kind):
    """A help command asks which other commands the user can run. That must not run the checks of the running one."""
    bot = Bot()

    async def callback(ctx):
        ...

    other = (bot.hybrid_group if kind == 'group' else bot.hybrid_command)(name='other')(callback)
    other.add_check(lambda ctx: False)
    other.update(with_app_command=False)

    @bot.hybrid_command()
    async def work(ctx):
        await ctx.send(f'{await work.can_run(ctx)} {await other.can_run(ctx)}')

    async with discord_with(bot) as (discord,):
        for kind in ('text', 'slash'):
            discord.invoke(kind, 'work', 1)
            await discord.replied('True False')


@text_and_slash
@pytest.mark.parametrize('group', [False, True])
@pytest.mark.asyncio
async def test_a_command_that_is_turned_off_stays_off(kind, group):
    bot = Bot()

    async def callback(ctx):
        await ctx.send('done')

    work = (bot.hybrid_group(fallback='get') if group else bot.hybrid_command())(callback)
    name = 'callback get' if group and kind == 'slash' else 'callback'
    async with discord_with(bot) as (discord,):
        discord.invoke(kind, name, 1)
        await discord.replied('done')
        for change in (lambda: None, lambda: work.update(help='new')):
            work.enabled = False
            change()
            discord.invoke(kind, name, 1)
            await discord.replied('DisabledCommand 1')
        work.enabled = True
        discord.invoke(kind, name, 1)
        await discord.replied('done')


@pytest.mark.asyncio
async def test_discord_gets_an_updated_command():
    bot = Bot()

    @bot.hybrid_command(name='old', description='old')
    async def work(ctx):
        await ctx.send(f'{ctx.command.name}, {ctx.command.description}')

    async with discord_with(bot) as (discord,):

        async def sync(name):
            await bot.tree.sync()
            assert {name: command['description'] for name, command in discord.registered().items()} == {name: work.description}
            discord.slash(name, 1)
            await discord.replied(f'{work.name}, {work.description}')

        await sync('old')
        work.update(description='new')
        await sync('old')
        work.update(name='new')
        await sync('old')
        bot.remove_command('old')
        bot.add_command(work)
        await sync('new')
