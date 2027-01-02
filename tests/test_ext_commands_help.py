"""The help command when several people use it at once, and when the bot changes it meanwhile.

Each section has the name of a bug in specs/help-command. Its tests fail without the fix.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import logging
import weakref
from types import SimpleNamespace
from typing import Any, List, Optional, Tuple

import discord
from discord import app_commands
from discord.ext import commands
import pytest

from fakes import payloads
from fakes.clock import settle, wall
from limits_application import BOT, Application, World

GUILD, ONE, TWO = 10, 20, 21  # two channels, each with a user of its own


class Bot(commands.Bot):
    """A bot that is logged in, as far as commands can tell. `sent` has what it wrote, and where."""

    def __init__(self, help_command: Optional[commands.HelpCommand] = None) -> None:
        intents = discord.Intents(guilds=True, guild_messages=True, message_content=True)
        super().__init__(command_prefix='!', intents=intents, help_command=help_command or commands.DefaultHelpCommand())
        self.sent: List[Tuple[int, str]] = []
        self.errors: List[Tuple[int, Exception]] = []

    async def log_in(self) -> None:
        await self._async_setup_hook()
        state: Any = self._connection
        state.user = discord.ClientUser(state=state, data=payloads.user(1, bot=True))  # type: ignore
        state.parse_guild_create(payloads.guild(GUILD, channels=[payloads.channel(ONE), payloads.channel(TWO)]))

        async def send_message(channel_id, *, params, **kwargs):
            self.sent.append((int(channel_id), params.payload['content']))
            return payloads.message(500, channel_id=str(channel_id), guild_id=str(GUILD))

        state.http.send_message = send_message

    async def context(self, channel: int, text: str = '!help') -> commands.Context:
        author = payloads.user(channel + 1000)
        data = payloads.message(100, channel_id=str(channel), guild_id=str(GUILD), content=text, author=author)
        message = self._connection.create_message(channel=self.get_channel(channel), data=data)  # type: ignore
        return await self.get_context(message)

    async def use(self, channel: int, text: str = '!help') -> None:
        await self.invoke(await self.context(channel, text))

    async def on_command_error(self, context, exception, /) -> None:
        self.errors.append((context.channel.id, exception))
        await super().on_command_error(context, exception)

    @property
    def channels(self) -> List[int]:
        return [channel for channel, _ in self.sent]


async def logged_in(help_command: Optional[commands.HelpCommand] = None) -> Bot:
    bot = Bot(help_command)
    await bot.log_in()
    return bot


class Gate:
    """A check, hook or anything else that lets everybody through, except for the first one in channel ONE, who waits."""

    def __init__(self) -> None:
        self.reached, self.opened = asyncio.Event(), asyncio.Event()

    async def __call__(self, ctx: Any) -> bool:
        if ctx.channel.id == ONE and not self.reached.is_set():
            self.reached.set()
            await self.opened.wait()
        return True


async def while_one_waits(bot: Bot, gate: Gate, meanwhile: Any, text: str = '!help') -> None:
    """ONE asks for help and gets to the gate. `meanwhile` happens, and then ONE goes on."""
    task = asyncio.create_task(bot.use(ONE, text))
    await asyncio.wait_for(gate.reached.wait(), 5)
    result = meanwhile()
    if result is not None:
        await result
    gate.opened.set()
    await task


async def nothing(ctx: commands.Context) -> None: ...


def refuse_one(ctx: commands.Context) -> bool:
    return ctx.channel.id != ONE


class Cog(commands.Cog):
    def __init__(self) -> None:
        self.ran: List[Tuple[str, int]] = []

    async def cog_check(self, ctx) -> bool:  # type: ignore
        self.ran.append(('check', ctx.channel.id))
        return True

    async def cog_before_invoke(self, ctx) -> None:
        self.ran.append(('before', ctx.channel.id))

    async def cog_after_invoke(self, ctx) -> None:
        self.ran.append(('after', ctx.channel.id))


# OwnCopy


@pytest.mark.parametrize('help_command', [commands.DefaultHelpCommand, commands.MinimalHelpCommand])
@pytest.mark.parametrize('place', ['check_once', 'check', 'before_invoke', 'help check'])
@pytest.mark.asyncio
async def test_each_user_gets_an_answer(help_command, place):
    bot, gate = await logged_in(help_command()), Gate()
    if place == 'help check':
        bot.help_command.add_check(gate)
    else:

        async def wait(ctx):
            return await gate(ctx)

        getattr(bot, place)(wait)

    await while_one_waits(bot, gate, lambda: bot.use(TWO))
    assert bot.channels == [TWO, ONE]


@pytest.mark.asyncio
async def test_overrides_see_their_own_use():
    seen = []

    class Help(commands.HelpCommand):
        async def prepare_help_command(self, ctx, command=None, /):
            self.asked = ctx.channel.id, command
            await gate(ctx)

        def get_destination(self):
            return self.context.author

        async def command_callback(self, ctx, /, *, command=None):
            seen.append((ctx.channel.id, self.context is ctx))
            await super().command_callback(ctx, command=command)

        async def send_command_help(self, command, /):
            seen.append((self.asked, self.context.channel.id, self.get_destination().id, command.name))

    bot, gate = await logged_in(Help()), Gate()
    for name in ('one', 'two'):
        bot.add_command(commands.Command(nothing, name=name))
    await while_one_waits(bot, gate, lambda: bot.use(TWO, '!help two'), '!help one')
    assert seen == [
        (ONE, True),
        (TWO, True),
        ((TWO, 'two'), TWO, TWO + 1000, 'two'),
        ((ONE, 'one'), ONE, ONE + 1000, 'one'),
    ]


@pytest.mark.parametrize('other', ['send_help', 'replace', 'remove'])
@pytest.mark.asyncio
async def test_an_answer_survives_what_others_do(other):
    bot, gate = await logged_in(), Gate()
    bot.check(gate)

    async def send_help():
        await (await bot.context(TWO, '!other')).send_help()

    def assign():
        bot.help_command = commands.MinimalHelpCommand() if other == 'replace' else None

    await while_one_waits(bot, gate, send_help if other == 'send_help' else assign)
    assert bot.channels == ([TWO, ONE] if other == 'send_help' else [ONE])


@pytest.mark.parametrize('used', [False, True])
@pytest.mark.asyncio
async def test_reinvoke_answers_who_was_refused(used):
    bot = await logged_in()
    bot.check_once(refuse_one)

    @bot.listen('on_command_error')
    async def again(ctx, error):
        await ctx.reinvoke()
        done.set()

    done = asyncio.Event()
    if used:
        await bot.use(TWO)
    await bot.use(ONE)
    await asyncio.wait_for(done.wait(), 5)
    assert bot.channels == [TWO] * used + [ONE]


@pytest.mark.asyncio
async def test_each_reinvoke_has_a_copy_of_its_own():
    """A use asks for itself once more, and then another one does when it has ended."""

    class Help(commands.DefaultHelpCommand):
        async def send_bot_help(self, mapping, /):
            ran.append(self)
            if len(ran) == 1:
                use = self.context._help_use
                await self.context.reinvoke()
                assert self.context._help_use is use

    bot, ran = await logged_in(Help()), []
    ctx = await bot.context(ONE)
    await bot.invoke(ctx)
    await ctx.reinvoke()
    assert len({id(copy) for copy in ran}) == len(ran) == 3
    assert not bot.errors


@pytest.mark.asyncio
async def test_help_inside_a_command():
    """A command that calls help waits for it, and another user asks for help meanwhile."""
    bot, gate = await logged_in(), Gate()

    @bot.command()
    async def outer(ctx):
        await ctx.invoke(bot.get_command('help'))
        await ctx.send('end')

    outer.add_check(gate)
    await bot.use(TWO)
    await while_one_waits(bot, gate, lambda: bot.use(TWO), '!outer')
    assert bot.channels == [TWO, TWO, ONE, ONE]


@pytest.mark.asyncio
async def test_copied_context_gets_its_own_answer():
    """Bots copy a Context to run a command somewhere else."""
    bot = await logged_in()
    ctx = await bot.context(ONE)
    await bot.invoke(ctx)
    other = await bot.context(TWO)
    other._help_use = ctx._help_use
    await bot.get_command('help').callback(other)  # type: ignore
    assert bot.channels == [ONE, TWO]


@pytest.mark.asyncio
async def test_a_context_can_be_used_again():
    class Help(commands.DefaultHelpCommand):
        async def send_bot_help(self, mapping, /):
            ran.append(self)

    class Other(Help): ...

    bot, ran = await logged_in(Help()), []
    ctx = await bot.context(ONE)
    await bot.invoke(ctx)
    await bot.invoke(ctx)
    bot.help_command = Other()
    await bot.get_command('help').callback(ctx)  # type: ignore
    assert [type(copy) for copy in ran] == [Help, Help, Other]
    assert ran[0] is not ran[1] and all(copy.context is ctx for copy in ran)


@pytest.mark.asyncio
async def test_uses_share_the_limits():
    attrs: Any = {
        'max_concurrency': commands.MaxConcurrency(1, per=commands.BucketType.default, wait=False),
        'cooldown': commands.CooldownMapping.from_cooldown(2, 60, commands.BucketType.default),
    }
    bot, gate = await logged_in(commands.DefaultHelpCommand(command_attrs=attrs)), Gate()

    @bot.before_invoke
    async def wait(ctx):
        await gate(ctx)

    await while_one_waits(bot, gate, lambda: bot.use(TWO))
    await bot.use(TWO)
    await bot.use(TWO)
    await asyncio.sleep(0)
    assert bot.channels == [ONE, TWO]
    assert [type(error) for _, error in bot.errors] == [commands.MaxConcurrencyReached, commands.CommandOnCooldown]


@pytest.mark.parametrize('end', ['error', 'cancel'])
@pytest.mark.parametrize('place', ['check', 'before_invoke', 'send'])
@pytest.mark.asyncio
async def test_a_use_that_fails_leaves_the_other_alone(end, place):
    attrs: Any = {'max_concurrency': commands.MaxConcurrency(2, per=commands.BucketType.default, wait=False)}
    bot, gate = await logged_in(commands.DefaultHelpCommand(command_attrs=attrs)), Gate()

    async def wait(ctx):
        await gate(ctx)
        if ctx.channel.id == ONE:
            raise commands.CommandError('fails')
        return True

    if place == 'send':
        send, one = bot.http.send_message, await bot.context(ONE)

        async def send_message(channel_id, **kwargs):
            if channel_id == ONE:
                await wait(one)
            return await send(channel_id, **kwargs)

        bot.http.send_message = send_message  # type: ignore
    else:
        getattr(bot, place)(wait)
    task = asyncio.create_task(bot.use(ONE))
    await asyncio.wait_for(gate.reached.wait(), 5)
    await bot.use(TWO)
    task.cancel() if end == 'cancel' else gate.opened.set()
    await asyncio.wait([task])
    await bot.use(TWO)
    assert bot.channels == [TWO, TWO]
    assert bot.get_command('help')._max_concurrency._mapping == {}  # type: ignore


# OwnHandler


class Handles(commands.DefaultHelpCommand):
    """A help command that fails, and remembers whose errors it handled."""

    def __init__(self, handled: Any = None, **options: Any) -> None:
        super().__init__(**options)
        self.handled = handled

    def copy(self):
        copy = super().copy()
        copy.handled = self.handled  # the same list, unlike what is passed to __init__
        return copy

    async def send_bot_help(self, mapping, /):
        raise commands.CommandError('fails')

    async def on_help_command_error(self, ctx, error, /):
        self.handled.append((ctx.channel.id, self.context and self.context.channel.id, str(error)))


@pytest.mark.parametrize('used', [False, True])
@pytest.mark.asyncio
async def test_refused_use_gets_to_its_own_handler(used):
    bot = await logged_in(Handles(handled := []))
    bot.check_once(refuse_one)
    if used:
        await bot.use(TWO)
    await bot.use(ONE)
    refused = ONE, ONE, 'The global check once functions failed.'
    assert handled == [(TWO, TWO, 'fails')] * used + [refused]


@pytest.mark.parametrize('cog', [False, True])
@pytest.mark.asyncio
async def test_each_error_gets_to_its_own_handler(cog):
    bot, gate = await logged_in(Handles(handled := [])), Gate()
    bot.help_command.cog = Cog() if cog else None
    bot.check(gate)
    await while_one_waits(bot, gate, lambda: bot.use(TWO))
    assert handled == [(TWO, TWO, 'fails'), (ONE, ONE, 'fails')]


@pytest.mark.parametrize('change', ['enters', 'leaves', 'moves', 'is unloaded', 'replaced'])
@pytest.mark.asyncio
async def test_handler_runs_if_the_cog_changes(change):
    bot, gate, cog = await logged_in(Handles(handled := [])), Gate(), Cog()
    bot.check(gate)
    await bot.add_cog(cog)
    help_command: Any = bot.help_command
    if change != 'enters':
        help_command.cog = cog

    def meanwhile():
        if change == 'is unloaded':
            return bot.remove_cog('Cog')
        if change == 'replaced':
            bot.help_command = None
        else:
            help_command.cog = {'enters': cog, 'leaves': None, 'moves': Cog()}[change]

    await while_one_waits(bot, gate, meanwhile)
    assert handled == [(ONE, ONE, 'fails')]


@pytest.mark.asyncio
async def test_error_is_logged_after_the_cog_was_left(caplog):
    class Fails(commands.DefaultHelpCommand):
        async def send_bot_help(self, mapping, /):
            raise commands.CommandError('fails')

    bot = await logged_in(Fails())
    bot.help_command.cog = Cog()
    bot.help_command.cog = None
    await bot.use(ONE)
    await asyncio.sleep(0)
    assert not bot.get_command('help').has_error_handler()  # type: ignore
    assert [record.getMessage() for record in caplog.records if record.levelno == logging.ERROR] == [
        'Ignoring exception in command help'
    ]


@pytest.mark.asyncio
async def test_handler_of_the_command_stays_after_the_cog_was_left():
    """Command.error also works for a help command without an override."""
    bot, handled = await logged_in(), []

    @bot.get_command('help').error  # type: ignore
    async def handler(*args):
        handled.append(args[-2].channel.id)

    bot.help_command.cog = Cog()
    bot.help_command.cog = None
    bot.check(refuse_one)
    await bot.use(ONE)
    assert handled == [ONE]


@pytest.mark.asyncio
async def test_override_wins_over_the_handler_of_the_command():
    bot, others = await logged_in(Handles(handled := [])), []

    @bot.get_command('help').error  # type: ignore
    async def handler(*args):
        others.append(args)

    await bot.use(ONE)
    assert handled == [(ONE, ONE, 'fails')] and not others


# OwnPages


@pytest.mark.asyncio
async def test_copies_do_not_share_positional_arguments():
    class Help(commands.DefaultHelpCommand):
        def __init__(self, lines, /, **options):
            super().__init__(**options)
            self.lines = lines

        async def send_bot_help(self, mapping, /):
            self.lines.append('end')
            await self.get_destination().send(' '.join(self.lines))

    bot = await logged_in(Help(['start']))
    await bot.use(ONE)
    await bot.use(TWO)
    assert bot.sent == [(ONE, 'start end'), (TWO, 'start end')]
    used = bot.help_command.copy()
    used.lines.append('end')
    assert used.copy().lines == ['start']


@pytest.mark.parametrize('help_command', [commands.DefaultHelpCommand, commands.MinimalHelpCommand])
@pytest.mark.parametrize('by', ['prefix', 'send_help'])
@pytest.mark.asyncio
async def test_passed_paginator_is_not_shared(help_command, by):
    bot, gate = await logged_in(help_command(paginator=commands.Paginator(prefix='<', suffix='>'))), Gate()

    @bot.command()
    async def listed(ctx): ...

    await bot.use(TWO)
    alone = bot.sent.pop()[1]
    listed.add_check(gate)  # the help command calls it for its list

    async def other():
        await (bot.use(TWO) if by == 'prefix' else (await bot.context(TWO, '!other')).send_help())

    await while_one_waits(bot, gate, other)
    assert alone.startswith('<') and 'listed' in alone
    assert bot.sent == [(TWO, alone), (ONE, alone)]


# CogStays


class Slow(commands.Converter):
    async def convert(self, ctx, argument):
        await ctx.bot.gate(ctx)
        return argument


class Parses(commands.DefaultHelpCommand):
    async def command_callback(self, ctx, /, *, command: Any = None):
        await ctx.send(f'{command} {ctx.args[1:]} {ctx.kwargs}')

    command_callback.__annotations__['command'] = Slow


async def parses(cog: commands.Cog, help_command: Any = Parses) -> Any:
    bot: Any = await logged_in(help_command())
    bot.gate, bot.cog = Gate(), cog
    await bot.add_cog(bot.cog)
    bot.help_command.cog = bot.cog
    return bot


@pytest.mark.asyncio
async def test_cog_check_runs_while_another_user_waits():
    class Refuses(commands.Cog):
        async def cog_check(self, ctx):  # type: ignore
            return ctx.channel.id != TWO

    bot = await parses(Refuses())
    await while_one_waits(bot, bot.gate, lambda: bot.use(TWO, '!help me'), '!help me')
    assert bot.sent == [(ONE, "me [] {'command': 'me'}")]


@pytest.mark.asyncio
async def test_help_command_is_in_its_cog_while_it_parses():
    bot = await parses(Cog())
    found = []
    await while_one_waits(bot, bot.gate, lambda: found.append(bot.help_command.cog), '!help me')
    assert found == [bot.cog] and bot.help_command.cog is bot.cog


@pytest.mark.asyncio
async def test_removed_cog_does_not_come_back():
    bot = await parses(Cog())
    await while_one_waits(bot, bot.gate, lambda: bot.remove_cog('Cog'), '!help me')
    assert bot.help_command.cog is None
    assert bot.cog.get_commands() == []
    assert bot.channels == [ONE]



@pytest.mark.asyncio
async def test_handler_finds_no_cog_in_the_arguments_after_a_failed_conversion():
    class Fails(Parses):
        async def on_help_command_error(self, ctx, error, /):
            handled.append((ctx.args, str(error)))

    def refuse(ctx):
        raise commands.BadArgument('no such topic')

    bot, handled = await parses(Cog(), Fails), []
    bot.gate = refuse
    ctx = await bot.context(ONE, '!help me')
    await bot.invoke(ctx)
    assert handled == [([ctx], 'no such topic')]


# CogHooks


@pytest.mark.parametrize('place', ['check', 'before_invoke'])
@pytest.mark.parametrize('change', ['enters', 'leaves', 'moves', 'is unloaded', 'replaced', 'comes back'])
@pytest.mark.asyncio
async def test_a_use_stays_in_the_cog_where_it_began(change, place):
    # With verify_checks the list of commands runs the checks of the help command once more
    bot, gate, cog, other = await logged_in(commands.DefaultHelpCommand(verify_checks=False)), Gate(), Cog(), Cog()
    help_command: Any = bot.help_command

    async def wait(ctx):
        return await gate(ctx)

    getattr(bot, place)(wait)
    await bot.add_cog(cog)
    if change != 'enters':
        help_command.cog = cog

    def meanwhile():
        if change == 'is unloaded':
            return bot.remove_cog('Cog')
        if change == 'replaced':
            bot.help_command = None
            return
        help_command.cog = {'enters': cog, 'leaves': None, 'moves': other, 'comes back': None}[change]
        if change == 'comes back':
            help_command.cog = cog

    await while_one_waits(bot, gate, meanwhile)
    assert cog.ran == ([] if change == 'enters' else [('check', ONE), ('before', ONE), ('after', ONE)])
    assert other.ran == []
    assert bot.channels == [ONE]


@pytest.mark.parametrize('fails', [False, True])
@pytest.mark.asyncio
async def test_a_use_goes_on_in_its_cog_after_it_was_reinvoked(fails):
    class Help(commands.DefaultHelpCommand):
        async def send_bot_help(self, mapping, /):
            ran.append(self)
            if fails and len(ran) == 1:
                raise commands.CommandError('fails')

    bot, cog, ran = await logged_in(Help()), Cog(), []
    await bot.add_cog(cog)
    bot.help_command.cog = cog

    @bot.before_invoke
    async def answer_twice(ctx):
        bot.help_command.cog = None
        try:
            await ctx.reinvoke()
        except commands.CommandError:
            assert fails

    await bot.use(ONE)
    assert len(ran) == 2 and ran[0] is not ran[1]
    assert cog.ran == [('check', ONE), ('before', ONE), ('after', ONE)]


@pytest.mark.asyncio
async def test_cog_error_handler_stays_too():
    class Fails(commands.DefaultHelpCommand):
        async def send_bot_help(self, mapping, /):
            await gate(self.context)
            raise commands.CommandError('fails')

    class Catches(commands.Cog):
        async def cog_command_error(self, ctx, error):
            caught.append((ctx.channel.id, str(error)))

    bot, gate, caught = await logged_in(Fails()), Gate(), []
    await bot.add_cog(cog := Catches())
    bot.help_command.cog = cog
    await while_one_waits(bot, gate, lambda: bot.remove_cog('Catches'))
    assert caught == [(ONE, 'fails')]


# LoggedCog


class Hears(commands.Cog):
    """A cog that handles the errors of its commands. Then the bot doesn't log them."""

    def __init__(self, handled: List[int], wait: Any = None) -> None:
        self.handled, self.wait = handled, wait

    async def cog_command_error(self, ctx, error) -> None:
        self.handled.append(ctx.channel.id)
        if self.wait is not None:
            await self.wait(ctx)


def log_of(caplog: pytest.LogCaptureFixture) -> List[str]:
    return [record.getMessage() for record in caplog.records if record.levelno == logging.ERROR]


@pytest.mark.parametrize('change', ['enters', 'moves to', 'leaves', 'moves away', 'is unloaded', 'replaced'])
@pytest.mark.asyncio
async def test_error_is_logged_if_no_handler_got_it(change, caplog):
    """It is logged if the cog where the use began has no handler, whatever cog the help command is in at the end."""
    bot, gate, hears = await logged_in(), Gate(), Hears(handled := [])
    help_command: Any = bot.help_command
    await bot.add_cog(hears)
    began_there = change not in ('enters', 'moves to')
    help_command.cog = hears if began_there else {'enters': None, 'moves to': Cog()}[change]

    @bot.check
    async def refuse(ctx):
        await gate(ctx)
        return False

    def meanwhile():
        if change == 'is unloaded':
            return bot.remove_cog('Hears')
        if change == 'replaced':
            bot.help_command = None
        else:
            help_command.cog = {'leaves': None, 'moves away': Cog()}.get(change, hears)

    await while_one_waits(bot, gate, meanwhile)
    assert handled == [ONE] * began_there
    assert log_of(caplog) == ['Ignoring exception in command help'] * (not began_there)


@pytest.mark.parametrize('way', ['leaves', 'enters'])
@pytest.mark.asyncio
async def test_context_has_the_cog_of_its_use_in_the_error_handler_of_the_bot(way):
    class Own(Bot):
        async def on_command_error(self, context, exception, /):
            seen.append(context.cog)

    bot, gate, cog, seen = Own(), Gate(), Cog(), []
    await bot.log_in()
    help_command: Any = bot.help_command
    before, after = (cog, None) if way == 'leaves' else (None, cog)
    help_command.cog = before

    @bot.check
    async def refuse(ctx):
        seen.append(ctx.cog)
        await gate(ctx)
        seen.append(ctx.cog)
        return False

    await while_one_waits(bot, gate, lambda: setattr(help_command, 'cog', after))
    assert seen == [before] * 3
    # Nobody uses this one yet
    assert (await bot.context(ONE)).cog is after


@pytest.mark.asyncio
async def test_error_of_a_use_that_was_refused_at_once_belongs_to_one_cog(caplog):
    """check_once comes before the use has a cog. The handler of the cog waits, and the help command leaves the cog."""
    bot, gate = await logged_in(), Gate()
    help_command: Any = bot.help_command
    await bot.add_cog(hears := Hears(handled := [], gate))
    help_command.cog = hears
    bot.check_once(refuse_one)
    await while_one_waits(bot, gate, lambda: setattr(help_command, 'cog', None))
    assert handled == [ONE] and log_of(caplog) == []


@pytest.mark.parametrize('when', ['check_once', 'check'])
@pytest.mark.asyncio
async def test_refused_use_makes_no_copy_and_no_reference_cycle(when):
    made = []

    class Help(commands.MinimalHelpCommand):
        def __init__(self, **options):
            if made:
                raise RuntimeError('a copy')
            made.append(self)
            super().__init__(**options)

    class Quiet(Bot):
        async def on_command_error(self, context, exception, /) -> None:
            # A log record would keep the error, and that the context
            heard.append((type(exception), context.cog))

    bot, heard = Quiet(Help()), []
    await bot.log_in()
    getattr(bot, when)(refuse_one)
    gc.collect()
    gc.disable()
    try:
        ctx = await bot.context(ONE)
        await bot.invoke(ctx)
        await settle()
        # The bot hears of the refusal, and not of an error in __init__
        assert heard == [(commands.CheckFailure, None)]
        ref = weakref.ref(ctx)
        del ctx
        assert ref() is None
    finally:
        gc.enable()


@pytest.mark.asyncio
async def test_error_arrives_if_the_help_command_can_not_be_copied():
    class Help(commands.MinimalHelpCommand):
        broken = False

        def __init__(self, **options):
            if self.broken:
                raise RuntimeError('a copy')
            super().__init__(**options)

        async def on_help_command_error(self, ctx, error, /): ...

    bot = await logged_in(Help())
    Help.broken = True
    bot.check_once(refuse_one)
    for channel in (ONE, TWO):
        # The handler is a method of the copy
        with pytest.raises(commands.CommandInvokeError, match='a copy'):
            await bot.use(channel)
    await settle()
    [(_, refused), (_, failed)] = bot.errors
    assert type(refused) is commands.CheckFailure
    assert isinstance(failed, commands.CommandInvokeError) and str(failed.original) == 'a copy'


# DirectUse


@pytest.mark.parametrize('command', [None, 'outer'])
@pytest.mark.asyncio
async def test_context_invoke_with_help_in_a_cog(command):
    bot = await logged_in()
    bot.help_command.cog = Cog()

    @bot.command(help='The text')
    async def outer(ctx):
        await ctx.invoke(bot.get_command('help'), **({'command': command} if command else {}))

    await bot.use(ONE, '!outer')
    await asyncio.sleep(0)
    assert not bot.errors
    assert bot.channels == [ONE] and 'The text' in bot.sent[0][1]


@pytest.mark.asyncio
async def test_help_inside_help_has_a_copy_of_its_own():
    """An override calls help again with the same Context, and then fails."""

    class Help(commands.DefaultHelpCommand):
        depth = 0

        async def send_bot_help(self, mapping, /):
            ran.append(self)
            if len(ran) == 1:
                await self.context.invoke(self.context.bot.get_command('help'))
                raise commands.CommandError('fails')

        async def on_help_command_error(self, ctx, error, /):
            handled.append(self)

    ran, handled = [], []
    bot = await logged_in(Help())
    await bot.use(ONE)
    assert len(ran) == 2 and ran[0] is not ran[1]
    assert len(handled) == 1 and handled[0] is ran[0]


# CheckOrder


@pytest.mark.parametrize('uses', [0, 1])
@pytest.mark.asyncio
async def test_both_checks_run_while_another_user_asks(uses):
    gate, ran = Gate(), []

    async def first(ctx):
        ran.append(('first', ctx.channel.id))
        return await gate(ctx) if ctx.bot.ready else True

    async def second(ctx):
        ran.append(('second', ctx.channel.id))
        return True

    class Help(commands.DefaultHelpCommand):
        @commands.check(first)
        @commands.check(second)
        async def command_callback(self, ctx, /, *, command=None):
            await super().command_callback(ctx, command=command)

    bot: Any = await logged_in(Help(verify_checks=False))
    bot.ready = False
    for _ in range(uses):
        await bot.use(TWO)
    bot.ready = True
    ran.clear()
    await while_one_waits(bot, gate, lambda: bot.use(TWO))
    assert ran == [('first', ONE), ('first', TWO), ('second', TWO), ('second', ONE)]


@pytest.mark.asyncio
async def test_commands_with_one_callback_keep_the_order_of_checks():
    async def callback(ctx): ...

    def first(ctx): ...

    def second(ctx): ...

    for check in (second, first):  # decorators apply from the bottom up
        commands.check(check)(callback)
    one, two = commands.Command(callback), commands.Command(callback)
    assert one.checks == two.checks == [first, second]
    two.add_check(first)
    assert one.checks == [first, second]


# KeepsChecks


@pytest.mark.parametrize('change', ['given to the bot', 'update', 'assigned again', 'both'])
@pytest.mark.asyncio
async def test_added_check_stays(change):
    help_command = commands.DefaultHelpCommand()
    help_command.add_check(refuse_one)
    bot = await logged_in(help_command)
    command: Any = bot.get_command('help')
    if change in ('update', 'both'):
        command.update(hidden=True)
        assert command.hidden
    if change in ('assigned again', 'both'):
        bot.help_command = commands.MinimalHelpCommand()
        bot.help_command = help_command
    await bot.use(ONE)
    await bot.use(TWO)
    assert bot.channels == [TWO]
    help_command.remove_check(refuse_one)
    await bot.use(ONE)
    assert bot.channels == [TWO, ONE]


@pytest.mark.asyncio
async def test_check_that_init_adds_stays():
    class Help(commands.DefaultHelpCommand):
        def __init__(self, **options):
            super().__init__(**options)
            self.add_check(refuse_one)

    bot = await logged_in(Help())
    for channel in (ONE, TWO, ONE):
        await bot.use(channel)
    assert bot.channels == [TWO]
    assert bot.get_command('help').checks == [refuse_one]  # type: ignore # not one for each use


@pytest.mark.asyncio
async def test_changed_command_attrs_apply_when_the_bot_gets_it():
    help_command = commands.DefaultHelpCommand(command_attrs={'checks': [refuse_one], 'hidden': False})
    help_command.add_check(added := lambda ctx: True)
    help_command.command_attrs.update(name='assist', hidden=True)
    bot = await logged_in(help_command)
    command: Any = bot.get_command('assist')
    assert command.hidden and command.checks == [refuse_one, added] and bot.get_command('help') is None


@pytest.mark.asyncio
async def test_checks_of_command_attrs_and_of_add_check_both_stay():
    def first(ctx): ...

    def second(ctx): ...

    def third(ctx): ...

    def added(ctx): ...

    help_command = commands.DefaultHelpCommand(command_attrs={'checks': [first, second]})
    command = help_command._command_impl
    help_command.add_check(added)
    bot = Bot(help_command)
    assert command.checks == [first, second, added]
    help_command.remove_check(first)
    bot.help_command = help_command
    assert command.checks == [second, added]  # a removed one doesn't come back
    help_command.command_attrs['checks'][1:] = [third]
    bot.help_command = help_command
    assert command.checks == [third, added]
    del help_command.command_attrs['checks']
    bot.help_command = help_command
    assert command.checks == [added]


@pytest.mark.asyncio
async def test_update_keeps_the_rest():
    """The state of the limits, the cog, and the callback that finds the copy of a use."""
    attrs: Any = {'cooldown': commands.CooldownMapping.from_cooldown(1, 60, commands.BucketType.default)}
    bot = await logged_in(commands.DefaultHelpCommand(command_attrs=attrs))
    bot.help_command.cog = cog = Cog()
    await bot.use(ONE)
    bot.get_command('help').update(brief='Brief')  # type: ignore
    await bot.use(TWO)
    await asyncio.sleep(0)
    assert bot.channels == [ONE] and [type(error) for _, error in bot.errors] == [commands.CommandOnCooldown]
    assert bot.help_command.cog is cog and bot.get_command('help').brief == 'Brief'  # type: ignore
    bot.get_command('help').reset_cooldown(await bot.context(TWO))  # type: ignore
    await bot.use(TWO)
    assert bot.channels == [ONE, TWO]


@pytest.mark.asyncio
async def test_second_update_keeps_the_first_one():
    bot = await logged_in()
    command: Any = bot.get_command('help')
    command.enabled = False
    command.extras = {'page': 1}
    command.update(brief='Brief')
    command.update(usage='[topic]')
    assert (command.brief, command.usage, command.enabled, command.extras) == ('Brief', '[topic]', False, {'page': 1})
    await bot.use(ONE)
    await asyncio.sleep(0)
    assert bot.channels == [] and [type(error) for _, error in bot.errors] == [commands.DisabledCommand]


# SendCancel


@pytest.mark.parametrize('entity', [(), ('other',), ('Cog',), ('group',)])
@pytest.mark.asyncio
async def test_cancelled_send_help_does_not_go_on(entity):
    bot = await logged_in()
    await bot.add_cog(Cog())
    bot.add_command(commands.Command(nothing, name='other'))
    bot.add_command(commands.Group(nothing, name='group'))

    async def hang(*args, **kwargs):
        sending.set()
        await asyncio.Event().wait()

    async def command():
        await ctx.send_help(*entity)
        went_on.append(True)

    sending, went_on = asyncio.Event(), []
    bot.http.send_message = hang  # type: ignore
    ctx = await bot.context(ONE, '!other')
    task = asyncio.create_task(command())
    await asyncio.wait_for(sending.wait(), 5)
    task.cancel()
    await asyncio.wait([task])
    assert task.cancelled() and not went_on


@pytest.mark.parametrize('error', [commands.CommandError('fails'), ValueError('fails')])
@pytest.mark.parametrize('entity', [(), ('help',), ('Cog',)])
@pytest.mark.asyncio
async def test_error_of_send_help_gets_to_the_handler(entity, error):
    class Help(commands.DefaultHelpCommand):
        async def send_bot_help(self, *args):
            raise error

        send_cog_help = send_command_help = send_bot_help

        async def on_help_command_error(self, ctx, error, /):
            handled.append((self.context is ctx, error))

    bot, handled = await logged_in(Help()), []
    await bot.add_cog(Cog())
    assert await (await bot.context(ONE, '!other')).send_help(*entity) is None
    ((own, found),) = handled
    assert own
    if isinstance(error, commands.CommandError):
        assert found is error
    else:
        assert type(found) is commands.CommandInvokeError and found.original is error is found.__cause__


@pytest.mark.asyncio
async def test_send_help_returns_what_it_did():
    class Help(commands.DefaultHelpCommand):
        async def send_bot_help(self, mapping, /):
            return 'bot'

        async def send_command_help(self, command, /):
            return command.name

    bot = await logged_in(Help())
    ctx = await bot.context(ONE, '!other')
    assert await ctx.send_help() == 'bot'
    assert await ctx.send_help('help') == 'help'
    assert await ctx.send_help('unknown') is None
    assert await ctx.send_help(object()) is None


# OnlyOwnCommand


@pytest.mark.parametrize('new', [None, commands.MinimalHelpCommand(command_attrs={'name': 'assist'})])
@pytest.mark.asyncio
async def test_own_command_named_help_stays(new):
    bot = Bot()
    bot.remove_command('help')
    bot.add_command(mine := commands.Command(nothing, name='help'))
    bot.help_command = new
    assert bot.get_command('help') is mine
    assert bot.help_command is new


@pytest.mark.asyncio
async def test_own_command_is_not_replaced():
    bot = Bot()
    bot.remove_command('help')
    bot.add_command(mine := commands.Command(nothing, name='help'))
    with pytest.raises(commands.CommandRegistrationError):
        bot.help_command = commands.MinimalHelpCommand()
    assert bot.get_command('help') is mine
    bot.remove_command('help')
    bot.help_command = new = commands.MinimalHelpCommand()
    assert bot.get_command('help') is new._command_impl


@pytest.mark.parametrize('conflict', ['name', 'alias'])
@pytest.mark.parametrize('removed', [False, True])
@pytest.mark.asyncio
async def test_refused_help_command_changes_nothing(conflict, removed):
    old = commands.DefaultHelpCommand(command_attrs={'aliases': ['h']})
    bot, cog = Bot(old), Cog()
    old.cog = cog
    bot.add_command(taken := commands.Command(nothing, name='taken'))
    if removed:
        bot.remove_command('help')
    before = bot.all_commands.copy()
    attrs: Any = {'name': 'taken'} if conflict == 'name' else {'aliases': ['taken']}
    with pytest.raises(commands.CommandRegistrationError):
        bot.help_command = commands.MinimalHelpCommand(command_attrs=attrs)
    assert bot.all_commands == before and bot.get_command('taken') is taken
    assert bot.help_command is old and old.cog is cog
    assert cog.get_commands() == [old._command_impl]


@pytest.mark.asyncio
async def test_help_command_can_take_the_name_of_the_old_one():
    bot = Bot(old := commands.DefaultHelpCommand(command_attrs={'aliases': ['h', 'commands']}))
    old.cog = Cog()
    new = commands.MinimalHelpCommand(command_attrs={'name': 'h'})
    bot.help_command = new
    assert bot.all_commands == {'h': new._command_impl} and old.cog is None
    bot.help_command = new
    assert bot.all_commands == {'h': new._command_impl} and bot.help_command is new
    bot.help_command = None
    assert bot.all_commands == {} and bot.help_command is None


@pytest.mark.asyncio
async def test_renamed_help_command_is_removed():
    bot = Bot()
    bot.get_command('help').update(name='assist')  # type: ignore
    bot.help_command = None
    assert bot.all_commands == {}


@pytest.mark.asyncio
async def test_wrong_type_changes_nothing():
    bot = Bot()
    old = bot.help_command
    with pytest.raises(TypeError):
        bot.help_command = object()  # type: ignore
    assert bot.help_command is old and bot.get_command('help')


# OldName


@pytest.mark.parametrize('name', ['help', 'taken', 'free'])
@pytest.mark.parametrize('new', ['another one', 'the same one'])
@pytest.mark.parametrize('removed_by', ['help_command', 'remove_command'])
@pytest.mark.asyncio
async def test_refused_help_command_changes_nothing_after_an_update(name, new, removed_by):
    """Command.update changes the name of a command, but not the names that the bot knows it by."""
    old = commands.DefaultHelpCommand(command_attrs={'aliases': ['h', 'commands']})
    bot = Bot(old)
    bot.add_command(taken := commands.Command(nothing, name='taken'))
    bot.get_command('help').update(name=name, aliases=['assist'])  # type: ignore
    before = bot.all_commands.copy()
    other = old if new == 'the same one' else commands.MinimalHelpCommand()
    other.command_attrs['name'] = 'taken'
    with pytest.raises(commands.CommandRegistrationError, match='The command taken is already'):
        bot.help_command = other
    assert bot.all_commands == before and bot.help_command is old
    # It can still be removed, also by the name from before. The bot takes the first name for that one, and the rest for aliases
    if removed_by == 'remove_command':
        assert bot.remove_command('help') is old._command_impl
    else:
        bot.help_command = None
    assert bot.all_commands == {'taken': taken}


@pytest.mark.asyncio
async def test_refused_help_command_changes_nothing_in_a_case_insensitive_bot():
    old = commands.DefaultHelpCommand(command_attrs={'name': 'Help', 'aliases': ['H']})
    bot = commands.Bot('!', intents=discord.Intents.none(), help_command=old, case_insensitive=True)
    bot.add_command(taken := commands.Command(nothing, name='Taken'))
    bot.get_command('help').update(name='Assist')  # type: ignore
    with pytest.raises(commands.CommandRegistrationError):
        bot.help_command = commands.MinimalHelpCommand(command_attrs={'name': 'TAKEN'})
    assert bot.all_commands == {'help': old._command_impl, 'h': old._command_impl, 'taken': taken}
    bot.remove_command('HELP')
    assert bot.all_commands == {'taken': taken}


# OwnListing


def listed(cog: commands.Cog) -> List[Any]:
    assert cog.get_commands() == list(cog.walk_commands())
    return cog.get_commands()


@pytest.mark.parametrize('remove_all', [False, True])
def test_cog_lists_the_help_commands_that_are_in_it(remove_all):
    class WithCommand(commands.Cog):
        @commands.command()
        async def mine(self, ctx): ...

    cog = WithCommand()
    mine = cog.get_commands()
    old, new = commands.DefaultHelpCommand(), commands.MinimalHelpCommand()
    bot = Bot(old)
    old.cog = cog
    assert listed(cog) == [*mine, old._command_impl]
    new.cog = cog
    bot.help_command = new
    assert listed(cog) == [*mine, new._command_impl]
    old.cog = cog
    new.cog = None
    assert listed(cog) == [*mine, old._command_impl]
    if remove_all:
        old.cog = None
        assert listed(cog) == mine


# HelpSpends: what help with a slash command does to cooldowns of app_commands. The cooldowns are in specs/command-concurrency


class Lists(commands.MinimalHelpCommand):
    """Help that only keeps what it listed, and what went wrong."""

    async def send_bot_help(self, mapping, /):
        listed = await self.filter_commands(self.context.bot.commands, sort=True)
        self.context.bot.happened.append([command.name for command in listed])

    async def on_help_command_error(self, ctx, error, /):
        ctx.bot.happened.append(error)


@contextlib.asynccontextmanager
async def with_slash_commands(*cogs: commands.Cog, help_command: Optional[commands.HelpCommand] = None):
    """A connected bot whose slash command `manual` sends help. `happened` has what the bot did."""

    class SlashBot(commands.Bot):
        async def on_command_error(self, ctx, error):
            self.happened.append(type(error.__cause__))

    bot: Any = SlashBot(**BOT)
    bot.happened = []
    bot.help_command = help_command or Lists(command_attrs={'hidden': True})

    @bot.hybrid_command()
    async def manual(ctx):
        await ctx.send_help()

    for cog in cogs:
        await bot.add_cog(cog)
    world = World()
    bot.app = app = Application(bot, 900, world)
    with wall(world.local):
        async with app.connected(memory=True):
            yield bot


async def slash(bot: Any, name: str, **kwargs: Any) -> None:
    bot.app.register()
    bot.app.slash(name, 1, **kwargs)
    await settle()


def add_ping(bot: Any, limit: Any) -> None:
    @bot.hybrid_command()
    @limit
    async def ping(ctx):
        bot.happened.append('pong')


@pytest.mark.parametrize('dynamic', [False, True])
@pytest.mark.asyncio
async def test_help_does_not_use_up_a_slash_cooldown(dynamic):
    asked = []

    def factory(interaction):
        asked.append(interaction)
        return app_commands.Cooldown(1, 60)

    async with with_slash_commands() as bot:
        limit = app_commands.checks.dynamic_cooldown(factory) if dynamic else app_commands.checks.cooldown(1, 60)
        add_ping(bot, limit)
        for name in ('manual', 'manual', 'ping', 'manual', 'ping'):
            await slash(bot, name)
        # A command is listed during its cooldown too, as text commands are
        listed = ['manual', 'ping']
        assert bot.happened == [listed, listed, 'pong', listed, app_commands.CommandOnCooldown]
        assert len(asked) == dynamic
        await slash(bot, 'ping', at=60)
        assert bot.happened[-1] == 'pong'


@pytest.mark.asyncio
async def test_help_does_not_use_up_its_own_slash_cooldown():
    class Manual(commands.Cog):
        @commands.hybrid_command()
        @app_commands.checks.cooldown(2, 60)
        async def guide(self, ctx):
            await ctx.send_help()

    async with with_slash_commands(Manual()) as bot:
        for _ in range(3):
            await slash(bot, 'guide')
        listed = ['guide', 'manual']
        assert bot.happened == [listed, listed, app_commands.CommandOnCooldown]


@pytest.mark.asyncio
async def test_help_leaves_out_slash_commands_that_the_user_may_not_use():
    """It failed if a check of app_commands refused the user for any command."""
    async with with_slash_commands() as bot:
        add_ping(bot, app_commands.checks.has_permissions(administrator=True))
        await slash(bot, 'manual')
        assert bot.happened == [['manual']]


@pytest.mark.asyncio
async def test_commands_that_are_used_while_help_waits_have_their_cooldown():
    """Only the checks that help runs leave cooldowns alone, not those of other tasks."""
    gate = Gate()

    async with with_slash_commands() as bot:
        add_ping(bot, app_commands.checks.cooldown(1, 60))

        @bot.hybrid_command()
        @app_commands.check(lambda interaction: gate(SimpleNamespace(channel=SimpleNamespace(id=ONE))))
        async def slow(ctx): ...

        await slash(bot, 'manual')
        assert gate.reached.is_set() and bot.happened == []
        await slash(bot, 'ping')
        await slash(bot, 'ping')
        gate.opened.set()
        await settle()
        assert bot.happened == ['pong', app_commands.CommandOnCooldown, ['manual', 'ping', 'slow']]


@pytest.mark.asyncio
async def test_cooldowns_count_again_after_help_in_the_same_task():
    async with with_slash_commands() as bot:
        add_ping(bot, app_commands.checks.cooldown(1, 60))

        @bot.hybrid_command()
        async def both(ctx):
            await ctx.send_help()
            ping = bot.get_command('ping')
            bot.happened.append(await ping.can_run(ctx))
            await ping.can_run(ctx)

        await slash(bot, 'both')
        assert bot.happened == [['both', 'manual', 'ping'], True, app_commands.CommandOnCooldown]


@pytest.mark.parametrize('how', ['create_task', 'dispatch'])
@pytest.mark.asyncio
async def test_cooldowns_count_in_tasks_that_a_check_starts(how):
    """Such a task has a copy of the context variables, and can use commands long after help is over."""
    go, started = asyncio.Event(), []

    async with with_slash_commands() as bot:
        add_ping(bot, app_commands.checks.cooldown(1, 60))

        @bot.listen()
        async def on_seen(ctx):
            await go.wait()
            bot.happened.append(await bot.get_command('ping').can_run(ctx))
            with pytest.raises(app_commands.CommandOnCooldown):
                await bot.get_command('ping').can_run(ctx)
            bot.happened.append('refused')

        async def check(interaction):
            if how == 'dispatch':
                bot.dispatch('seen', interaction._baton)
            else:
                started.append(asyncio.create_task(on_seen(interaction._baton)))
            return True

        @bot.hybrid_command()
        @app_commands.check(check)
        async def slow(ctx): ...

        await slash(bot, 'manual')
        listed = ['manual', 'ping', 'slow']
        assert bot.happened == [listed]
        go.set()
        await settle()
        assert bot.happened == [listed, True, 'refused']


@pytest.mark.asyncio
async def test_cooldowns_count_in_tasks_that_a_check_waits_for():
    """They are tasks of their own, like those that go on. What the check does itself counts nothing."""
    async with with_slash_commands() as bot:
        add_ping(bot, app_commands.checks.cooldown(1, 60))

        @bot.hybrid_command()
        @app_commands.check(lambda interaction: looks(interaction._baton))
        async def slow(ctx): ...

        async def looks(ctx):
            ping = bot.get_command('ping')
            # Waiting for a thread is still the same task
            await asyncio.to_thread(str)
            bot.happened.append([await ping.can_run(ctx), await ping.can_run(ctx)])
            first, second = await asyncio.gather(ping.can_run(ctx), ping.can_run(ctx), return_exceptions=True)
            bot.happened.append([first, type(second)])
            bot.happened.append(await ping.can_run(ctx))
            return True

        await slash(bot, 'manual')
        listed = ['manual', 'ping', 'slow']
        assert bot.happened == [[True, True], [True, app_commands.CommandOnCooldown], True, listed]


@pytest.mark.asyncio
async def test_help_fails_if_a_check_is_broken():
    """Only a refusal leaves a command out of the list. Nobody would notice the error otherwise."""
    async with with_slash_commands() as bot:

        @app_commands.check
        def broken(interaction):
            raise LookupError

        add_ping(bot, broken)
        await slash(bot, 'manual')
        [error] = bot.happened
        assert isinstance(error, commands.CommandInvokeError) and isinstance(error.original, LookupError)


@pytest.mark.asyncio
async def test_help_lists_text_commands_during_their_cooldown():
    async with with_slash_commands() as bot:
        add_ping(bot, commands.cooldown(1, 60, commands.BucketType.user))
        await slash(bot, 'ping')
        await slash(bot, 'manual')
        assert bot.happened == ['pong', ['manual', 'ping']]
