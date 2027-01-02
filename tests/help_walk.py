"""Takes real help commands through every step of the state graphs of specs/help-command, and compares them after each one.

The graphs come from TLC, see graph.py there. `Real` has a bot with one help command. Code of the user (checks, converters,
hooks, the help command itself, error handlers) stops at a gate, and the walk decides how it goes on. Nothing of the
library is replaced, except for the request that sends a message. `Real.seen` reads what a user of the library could see.
"""

from __future__ import annotations

import asyncio
import contextvars
import copy
import importlib.util
import json
import logging
import pathlib
import re
from typing import Any, List, Optional, Tuple

import discord
from discord.ext import commands

from fakes import payloads

SPEC = pathlib.Path(__file__).resolve().parents[1] / 'specs' / 'help-command'
_module = importlib.util.spec_from_file_location('help_graph', SPEC / 'graph.py')
assert _module and _module.loader
graph = importlib.util.module_from_spec(_module)
_module.loader.exec_module(graph)

GUILD = 10
WHO: contextvars.ContextVar[int] = contextvars.ContextVar('who')  # the use that a task belongs to


class Mismatch(AssertionError):
    """The library did something else than the model."""


class Failed(commands.CommandError):
    """An error of user code."""


class Graph:
    def __init__(self, name: str) -> None:
        data = json.loads((SPEC / 'graphs' / f'{name}.graph').read_text(encoding='utf8'))
        self.source: str = data['source']
        self.labels: List[Tuple[Any, str]] = [(who, what) for who, what in data['labels']]
        self.initial: List[Tuple[int, Any]] = data['initial']  # and how the help command and its cogs are made
        self.steps: List[List[Tuple[int, int]]] = data['steps']
        self.states: List[Any] = [data['seen'][seen] for seen in data['states']]


class Use:
    """What is known about one use, in the order of Graph.tla."""

    def __init__(self) -> None:
        self.task: Optional[asyncio.Task[str]] = None
        self.gate: Optional[Tuple[str, asyncio.Future[None]]] = None
        self.by = self.cogcheck = self.before = self.after = self.errcog = self.ran = 0
        self.pages, self.checks, self.handled = set(), set(), set()
        self.raised = self.logged = False

    def seen(self) -> List[Any]:
        out = 'none'
        if self.task is None:
            pc = 'idle'
        elif self.task.done():
            pc, out = 'done', 'cancelled' if self.task.cancelled() else self.task.result()
        else:
            pc = self.gate[0] if self.gate else 'slot'
        found = pc, self.by, self.pages, self.cogcheck, self.checks, self.before, self.after
        rest = self.handled, self.logged, self.errcog, out
        return [sorted(part) if isinstance(part, set) else part for part in (*found, *rest)]


class Logged(logging.Handler):
    """Tells a walk which uses have an error in the log."""

    def __init__(self, walk: Real) -> None:
        super().__init__()
        self.walk = walk

    def emit(self, record: logging.LogRecord) -> None:
        self.walk.uses[WHO.get()].logged = True


class Real:
    """A bot with one help command that somebody can use in several channels, one for each use."""

    def __init__(self, name: str) -> None:
        constants = {**graph.GRAPHS, **graph.BIG}[name]
        self.limited = constants['Limit'] == 'TRUE'
        self.numbers = [int(number) for number in re.findall(r'\d+', constants['Uses'])]
        self.cog_numbers = [int(number) for number in re.findall(r'\d+', constants['Cogs'])]
        intents = discord.Intents(guilds=True, guild_messages=True, message_content=True)
        walk = self

        class Bot(commands.Bot):
            async def on_command_error(self, ctx, error, /):
                walk.uses[ctx.channel.id - 20].raised = True
                await super().on_command_error(ctx, error)

        self.bot = Bot(command_prefix='!', intents=intents, help_command=None)
        self.bot.check_once(self.gate_of('once'))
        self.bot.check(self.gate_of('global'))
        self.bot.before_invoke(self.gate_of('before'))
        self.bot.after_invoke(self.gate_of('after'))

        self.bot.add_command(commands.Command(self.gate_of('other'), name='other'))
        self.messages = {
            (who, text): payloads.message(
                100 + who, channel_id=str(20 + who), guild_id=str(GUILD), content=text, author=payloads.user(30 + who)
            )
            for who in self.numbers
            for text in ('!other', '!help x')
        }

    def begin(self, cog: int, overridden: bool, hearing: List[int]) -> None:
        """Nobody has used the help command yet. It and the cogs are new ones, and hold all that lasts."""
        self.uses = {who: Use() for who in self.numbers}
        self.cogs = {number: self.make_cog(number, number in hearing) for number in self.cog_numbers}
        self.help = self.make_help(overridden)
        self.bot.help_command = self.help
        self.help.cog = self.cogs.get(cog)
        # Which of the two own checks is the first now
        self.labels = {check.label: number for number, check in enumerate(self.command().checks, 1)}

    def command(self) -> Any:
        return self.bot.get_command('help')

    async def log_in(self) -> None:
        await self.bot._async_setup_hook()
        state = self.bot._connection
        state.user = discord.ClientUser(state=state, data=payloads.user(1, bot=True))  # type: ignore
        channels = [payloads.channel(20 + who) for who in self.numbers]
        state.parse_guild_create(payloads.guild(GUILD, channels=channels))  # type: ignore

        async def send_message(channel_id, *, params, **kwargs):
            lines = {int(who) for who in re.findall(r'line of (\d)', params.payload['content'])}
            self.uses[WHO.get()].pages |= lines
            await self.stop('send')
            return payloads.message(500, channel_id=str(channel_id), guild_id=str(GUILD))

        state.http.send_message = send_message

    async def stop(self, name: str) -> None:
        use, future = self.uses[WHO.get()], asyncio.get_running_loop().create_future()
        use.gate = name, future
        try:
            await future
        finally:
            use.gate = None

    def gate_of(self, name: str) -> Any:
        async def gate(ctx):
            await self.stop(name)
            return True

        return gate

    def own_check(self, label: str) -> Any:
        async def check(ctx):
            use = self.uses[WHO.get()]
            use.checks.add(self.labels[label])
            use.ran += 1  # one check can run twice
            await self.stop(f'own{use.ran}')
            return True

        check.label = label
        return check

    def make_help(walk, overridden: bool) -> commands.HelpCommand:
        class Slow(commands.Converter):
            async def convert(self, ctx, argument):
                await walk.stop('parse')
                return argument

        class Help(commands.DefaultHelpCommand):
            async def prepare_help_command(self, ctx, command=None, /):
                await super().prepare_help_command(ctx, command)
                if self.context is not discord.utils.MISSING:
                    walk.uses[WHO.get()].by = self.context.channel.id - 20
                self.paginator.add_line(f'line of {WHO.get()}')

            async def filter_commands(self, commands, /, **kwargs):
                await walk.stop('body')
                return await super().filter_commands(commands, **kwargs)

            def get_ending_note(self):
                return f'line of {WHO.get()}'

            @commands.check(walk.own_check('one'))
            @commands.check(walk.own_check('two'))
            async def command_callback(self, ctx, /, *, command=None):
                await super().command_callback(ctx)

            command_callback.__annotations__['command'] = Slow

        if overridden:

            async def on_help_command_error(self, ctx, error, /):
                context = self.context
                walk.uses[WHO.get()].handled.add(0 if context is discord.utils.MISSING else context.channel.id - 20)
                await walk.stop('handler')

            Help.on_help_command_error = on_help_command_error
        attrs: Any = {'max_concurrency': commands.MaxConcurrency(1, per=commands.BucketType.default, wait=True)}
        return Help(verify_checks=False, paginator=commands.Paginator(), command_attrs=attrs if walk.limited else {})

    def make_cog(walk, number: int, hears: bool) -> commands.Cog:
        class Cog(commands.Cog, name=f'Cog {number}'):
            async def cog_check(self, ctx):
                walk.uses[WHO.get()].cogcheck = number
                await walk.stop('cog')
                return True

            async def cog_before_invoke(self, ctx):
                walk.uses[WHO.get()].before = number

            async def cog_after_invoke(self, ctx):
                walk.uses[WHO.get()].after = number

        class HearingCog(Cog, name=f'Cog {number}'):
            async def cog_command_error(self, ctx, error):
                walk.uses[WHO.get()].errcog = number
                await walk.stop('cogerror')

        return HearingCog() if hears else Cog()

    async def start(self, who: int, kind: str) -> str:
        WHO.set(who)
        text = '!other' if kind in ('send', 'direct') else '!help x'
        channel: Any = self.bot.get_channel(20 + who)
        data: Any = copy.deepcopy(self.messages[who, text])
        ctx = await self.bot.get_context(self.bot._connection.create_message(channel=channel, data=data))
        try:
            if kind == 'prefix':
                await self.bot.invoke(ctx)
                await asyncio.sleep(0)  # on_command_error runs in a task of its own
                return 'raised' if self.uses[who].raised else 'ok'
            if kind == 'send':
                await ctx.send_help()
            elif kind == 'direct':
                await ctx.invoke(self.command())
            else:
                await ctx.reinvoke()
        except Exception as error:
            original = getattr(error, 'original', error)
            if isinstance(original, (TypeError, AttributeError)):
                return 'crash'
            if isinstance(original, Failed):
                return 'raised'
            raise
        return 'ok'

    async def do(self, who: int, what: str) -> None:
        use = self.uses.get(who)
        if what == 'cog':
            self.help.cog = self.cogs[who]
        elif what == 'nocog':
            self.help.cog = None
        elif what == 'replace':
            self.bot.help_command = commands.MinimalHelpCommand()
        elif what == 'cancel':
            use.task.cancel()  # type: ignore
        elif what in ('step', 'fail'):
            future = use.gate[1]  # type: ignore
            future.set_exception(Failed()) if what == 'fail' else future.set_result(None)
        else:
            use.task = asyncio.create_task(self.start(who, what))  # type: ignore
        await self.settle()

    async def settle(self) -> None:
        ready = asyncio.get_running_loop()._ready  # type: ignore # of CPython
        while ready:
            await asyncio.sleep(0)

    def seen(self) -> Any:
        cog = self.help.cog
        number = next((number for number, one in self.cogs.items() if one is cog), 0)
        return [number, [use.seen() for use in self.uses.values()]]

    def has_slot(self, who: int) -> bool:
        """Whether a use that waited for the slot has gone on. In the model that is a step of its own."""
        gate = self.uses[who].gate
        others = [use.gate for number, use in self.uses.items() if number != who]
        return (
            gate is not None
            and gate[0] == 'parse'
            and not any(g and g[0] in ('parse', 'before', 'body', 'send') for g in others)
        )

    async def end(self) -> None:
        for use in self.uses.values():
            while use.task is not None and not use.task.done():
                use.task.cancel()
                await self.settle()


class Tour:
    """Chooses steps until every one was taken. No run comes back to a state, since each use only goes on."""

    def __init__(self, model: Graph) -> None:
        self.model = model
        self.taken = [0] * len(model.steps)  # so many steps of a state, and all that comes after them, were taken
        self.left = {(at, number) for at, steps in enumerate(model.steps) for number in range(len(steps))}

    def has_more(self, at: int) -> bool:
        steps = self.model.steps[at]
        while self.taken[at] < len(steps):
            number = self.taken[at]
            if (at, number) in self.left or self.has_more(steps[number][1]):
                return True
            self.taken[at] += 1
        return False

    def choose(self, at: int) -> Optional[Tuple[int, int]]:
        if not self.has_more(at):
            return None
        number = self.taken[at]
        self.left.discard((at, number))
        return self.model.steps[at][number]


async def walk(name: str) -> int:
    """Takes all steps of a graph, and returns how many there are."""
    model = Graph(name)
    tour = Tour(model)
    real = Real(name)
    await real.log_in()
    logger, logged = logging.getLogger('discord.ext.commands.bot'), Logged(real)
    logger.addHandler(logged)
    try:
        await take_all(name, model, tour, real)
    finally:
        logger.removeHandler(logged)
    assert not tour.left
    return sum(map(len, model.steps))


async def take_all(name: str, model: Graph, tour: Tour, real: Real) -> None:
    for initial, (overridden, hearing) in model.initial:
        while tour.has_more(initial):
            at, path = initial, []
            real.begin(model.states[at][0], overridden, hearing)
            while True:
                expected, found = model.states[at], real.seen()
                waits = [use[0] == 'slot' for use in expected[1]]
                for who, waiting in enumerate(waits, 1):
                    if waiting and real.has_slot(who):
                        found[1][who - 1][0] = 'slot'
                if found != expected:
                    await real.end()  # without `HidesCancel` the library swallows a cancellation, and closing the event loop would hang
                    raise Mismatch(
                        f'{name}, overridden={overridden}, hearing={hearing}: {path}\nmodel   {expected}\nlibrary {found}'
                    )
                step = tour.choose(at)
                if step is None:
                    break
                (who, what), at = model.labels[step[0]], step[1]
                path.append((who, what))
                if not (what == 'step' and waits[who - 1]):
                    await real.do(who, what)
            await real.end()


class Registration:
    """A bot, two help commands, a cog that both can be in, and a command of the owner's own."""

    def __init__(self, name: str) -> None:
        names = ('help', 'help') if name == 'same-name' else ('help', 'play')
        self.helps = {
            number: commands.DefaultHelpCommand(command_attrs={'name': name}) for number, name in enumerate(names, 1)
        }
        intents = discord.Intents.none()
        self.bot = commands.Bot(command_prefix='!', intents=intents, help_command=self.helps[1])
        self.cog = commands.Cog()
        self.refused = False

    def do(self, who: Any, what: str) -> None:
        self.refused = False
        if what == 'assign':
            try:
                self.bot.help_command = self.helps.get(who)
            except commands.CommandRegistrationError:
                self.refused = True
        elif what == 'check':
            self.helps[who].add_check(self.check)
        elif what == 'update':
            self.helps[who]._command_impl.update(hidden=True)
        elif what == 'rename':
            command = self.helps[who]._command_impl
            command.update(name='play' if command.name == 'help' else 'help')
        elif what == 'cog':
            self.helps[who].cog = self.cog
        elif what == 'nocog':
            self.helps[who].cog = None
        elif what == 'remove':
            self.bot.remove_command(who)
        else:

            @self.bot.command(name=who)
            async def own(ctx): ...

    @staticmethod
    def check(ctx) -> bool:
        return True

    def seen(self) -> Any:
        numbers: Any = {help._command_impl: number for number, help in self.helps.items()}
        registered = [self.bot.get_command(name) for name in ('help', 'play')]
        return [
            *[command and numbers.get(command, 9) or 0 for command in registered],
            [help._command_impl.name for help in self.helps.values()],
            next((number for number, help in self.helps.items() if help is self.bot.help_command), 0),
            [help.cog is self.cog for help in self.helps.values()],
            [numbers[command] for command in self.cog.get_commands()],
            [self.check in help._command_impl.checks for help in self.helps.values()],
            self.refused,
        ]


def walk_registration(name: str) -> int:
    """Takes all steps of a graph of HelpRegistration, and returns how many there are."""
    model = Graph(name)
    tour = Tour(model)
    (at, _), *others = model.initial
    assert not others
    start = at
    while tour.has_more(start):
        at, path, real = start, [], Registration(name)
        while True:
            expected, found = model.states[at], real.seen()
            if found != expected:
                raise Mismatch(f'{name}: {path}\nmodel   {expected}\nlibrary {found}')
            step = tour.choose(at)
            if step is None:
                break
            (who, what), at = model.labels[step[0]], step[1]
            path.append((who, what))
            real.do(who, what)
    assert not tour.left
    return sum(map(len, model.steps))
