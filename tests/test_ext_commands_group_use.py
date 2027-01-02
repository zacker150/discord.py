"""One use of a command in a group, while its extension changes. See GroupUse.tla in specs/command-concurrency."""

from __future__ import annotations

import asyncio
from unittest import mock

import pytest

from discord.ext import commands

from extension_files import ext, gates  # noqa: F401
from fakes.clock import settle
from test_ext_commands_help import ONE, TWO, logged_in

# "!root sub leaf". Everything that a use does before the callback of the root can wait at a gate, and so can the callback
SOURCE = """
@commands.group(case_insensitive=True)
@commands.max_concurrency(1, wait=True)
async def root(ctx):
    gates.log.append(f'{version} root {{ctx.invoked_subcommand}}')
    await gates.step(ctx, 'callback')

@root.before_invoke
async def before(ctx):
    await gates.step(ctx, 'hook')

@root.group({sub})
async def sub(ctx):
    gates.log.append(f'{version} sub {{ctx.invoked_subcommand}}')

@sub.command(aliases=['LEAF2'])
async def leaf(ctx):
    gates.log.append('{version} leaf')

async def setup(bot):
    bot.add_command(root)
    if '{version}' in gates.fail:
        raise RuntimeError
"""


async def make_bot(gates):
    async def step(ctx, name):
        if (ctx.channel.id, name) in gates.hold:
            await gates.wait(name)
        return True

    gates.step = step
    bot = await logged_in()
    bot.completed = []

    @bot.check_once
    async def once(ctx):
        return await step(ctx, 'once')

    @bot.check
    async def check(ctx):
        return ctx.command.qualified_name != 'root' or await step(ctx, 'check')

    @bot.event
    async def on_command_completion(ctx):
        bot.completed.append(ctx.channel.id)

    return bot


async def change(bot, gates, ext, how):
    if how == 'unload':
        await bot.unload_extension('ext_groups')
    else:
        ext('ext_groups.py', SOURCE.format(version='new', sub=''))
        if how == 'reload':
            await bot.reload_extension('ext_groups')
            return
        # Without a roll-back that works, the old version stays away
        gates.fail |= {'new'} if how == 'roll-back' else {'new', 'old'}
        with pytest.raises(commands.ExtensionFailed if how == 'roll-back' else RuntimeError):
            await bot.reload_extension('ext_groups')


@pytest.mark.parametrize('how', ['unload', 'reload', 'roll-back', 'failed roll-back'])
@pytest.mark.parametrize('at', ['once', 'check', 'slot', 'hook', 'callback'])
@pytest.mark.parametrize('alone', [False, True])
@pytest.mark.asyncio
async def test_use_that_waits_keeps_its_subcommand(gates, ext, how, at, alone):
    """It ran the groups of the old version, and then nothing, and reported success."""
    bot = await make_bot(gates)
    ext('ext_groups.py', SOURCE.format(version='old', sub='invoke_without_command=True' if alone else ''))
    await bot.load_extension('ext_groups')
    tasks = []
    if at == 'slot':
        gates.hold.add((TWO, 'callback'))
        tasks.append(asyncio.create_task(bot.use(TWO, '!root')))
        await gates.until('callback')
    else:
        gates.hold.add((ONE, at))
    tasks.append(asyncio.create_task(bot.use(ONE, '!root SUB LEAF2' if alone else '!root Sub leaf')))
    await settle()
    gates.log.clear()
    gates.hold.clear()

    await change(bot, gates, ext, how)
    gates.release('callback' if at == 'slot' else at)
    await asyncio.gather(*tasks)
    await settle()
    expected = ['old root root sub', 'old sub root sub leaf', 'old leaf']
    if at == 'callback':
        del expected[0]
    if alone:
        expected.remove('old sub root sub leaf')
    assert gates.log == expected
    assert bot.completed[-1] == ONE and bot.errors == []

    gates.log.clear()
    await bot.use(ONE, '!root sub')
    version = {'reload': 'new', 'roll-back': 'old'}.get(how)
    assert gates.log == ([f'{version} root root sub', f'{version} sub None'] if version else [])


@pytest.mark.asyncio
async def test_hook_can_add_the_subcommand_of_the_use(gates):
    bot = await make_bot(gates)

    @commands.group()
    async def root(ctx): ...

    @root.before_invoke
    async def before(ctx):
        root.add_command(leaf)

    @commands.command()
    async def leaf(ctx):
        gates.log.append('leaf')

    bot.add_command(root)
    await bot.use(ONE, '!root leaf')
    assert gates.log == ['leaf']


@pytest.mark.parametrize('words', ['root', 'root sub'])
@pytest.mark.parametrize('at', ['once', 'hook'])
@pytest.mark.asyncio
async def test_use_keeps_its_subcommand_if_the_group_gets_another_one(gates, ext, at, words):
    """The use finds both: the one that it began with, and the one that is in the group now."""
    bot = await make_bot(gates)
    ext('ext_groups.py', SOURCE.format(version='old', sub=''))
    await bot.load_extension('ext_groups')
    gates.hold.add((ONE, at))
    task = asyncio.create_task(bot.use(ONE, '!root sub leaf'))
    await gates.until(at)
    group = bot.get_command(words)
    name = group.commands.pop().name
    group.remove_command(name)

    @group.command(name=name)
    async def other(ctx, *, rest=''):
        gates.log.append('other')

    gates.log.clear()
    gates.hold.clear()
    gates.release(at)
    await task
    assert gates.log == ['old root root sub', 'old sub root sub leaf', 'old leaf']
    gates.log.clear()
    await bot.use(ONE, '!root sub leaf')
    assert gates.log[-1] == 'other'


@pytest.mark.asyncio
async def test_bot_with_a_get_context_of_its_own_keeps_the_subcommand(gates, ext):
    """Its Context doesn't call __init__ of the library either."""

    class Context(commands.Context):
        def __init__(self, other):
            self.__dict__.update((name, value) for name, value in vars(other).items() if name != '_subcommands')

    bot = await make_bot(gates)
    get_context = bot.get_context

    async def own(message, **kwargs):
        ctx = Context(await get_context(message))
        assert ctx._subcommands is None
        return ctx

    bot.get_context = own
    ext('ext_groups.py', SOURCE.format(version='old', sub=''))
    await bot.load_extension('ext_groups')
    gates.hold.add((ONE, 'once'))
    task = asyncio.create_task(bot.use(ONE, '!root sub leaf'))
    await gates.until('once')
    gates.log.clear()
    await bot.unload_extension('ext_groups')
    gates.release('once')
    await task
    assert gates.log == ['old root root sub', 'old sub root sub leaf', 'old leaf']


@pytest.mark.asyncio
async def test_context_of_a_group_that_is_invoked_directly(gates, ext):
    """Group.invoke notes the subcommands itself, here because the command of the context is another one."""
    bot = await make_bot(gates)
    ext('ext_groups.py', SOURCE.format(version='old', sub=''))
    await bot.load_extension('ext_groups')
    ctx = await bot.context(ONE, '!nothing sub leaf')
    assert ctx.command is None and ctx._subcommands is None
    group = ctx.command = bot.get_command('root')
    await group.invoke(ctx)
    assert gates.log[-1] == 'old leaf'


@pytest.mark.parametrize('kind', [mock.Mock, mock.MagicMock])
@pytest.mark.asyncio
async def test_group_can_be_invoked_with_a_mock_of_a_context(gates, ext, kind):
    """Tests of a bot do that. Each attribute that they don't set is another mock."""
    bot = await make_bot(gates)
    ext('ext_groups.py', SOURCE.format(version='old', sub=''))
    await bot.load_extension('ext_groups')
    ctx = kind(spec=commands.Context)
    for name, value in vars(await bot.context(ONE, '!root sub leaf')).items():
        if name != '_subcommands':
            setattr(ctx, name, value)
    await bot.get_command('root').invoke(ctx)
    assert gates.log[-1] == 'old leaf'


@pytest.mark.asyncio
async def test_reinvoke_keeps_the_subcommand(gates, ext):
    """An error handler can use the same context again after a reload."""
    bot = await make_bot(gates)
    ext('ext_groups.py', SOURCE.format(version='old', sub=''))
    await bot.load_extension('ext_groups')
    ctx = await bot.context(ONE, '!root sub leaf')
    await bot.unload_extension('ext_groups')
    await ctx.reinvoke()
    assert gates.log == ['old root root sub', 'old sub root sub leaf', 'old leaf']
