"""Drives real commands along the state graphs of specs/command-concurrency, and compares every step.

The graphs come from TLC, see graph.py there. The README there has the mapping between the models and the library.

`Limits` is the real side of CommandConcurrency: one or two real bots with one command that has max_concurrency. Events
come in the way the gateway delivers them. User code (checks, converters, hooks, callbacks, error handlers) stops at a
gate, and the walk decides how it goes on. `Tour` chooses the steps.

Nothing of the library is replaced or set. `project` only reads: the state of a task comes from where its coroutine is
suspended, not from what the walk did before.
"""

from __future__ import annotations

import asyncio
import collections
import contextvars
import copy
import heapq
import importlib.util
import itertools
import json
import math
import operator
import pathlib
import sys
import types
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

import discord
from discord import app_commands
from discord.ext import commands
from discord.ext.commands import cooldowns

from fakes.clock import FakeClockLoop, settle, wall
from fakes.messages import timestamp
from limits_application import BOT, GUILD, NOW, Application, World

SPEC = pathlib.Path(__file__).resolve().parents[1] / 'specs' / 'command-concurrency'
_module = importlib.util.spec_from_file_location('limits_graph', SPEC / 'graph.py')
assert _module and _module.loader
graph = importlib.util.module_from_spec(_module)
sys.modules[_module.name] = graph
_module.loader.exec_module(graph)


class Mismatch(AssertionError):
    """The library did something else than the model."""


class Crash(Exception):
    """An error of user code that is not a CommandError."""


class GaveUp(commands.CommandError):
    """An override of prepare that turns a cancellation into an error, like one with a time limit."""


def describe(error) -> Tuple[Any, ...]:
    """Everything that a user can read off an error, with the types."""
    if isinstance(error, commands.MaxConcurrencyReached):
        details: Tuple[Any, ...] = (error.number, error.per, str(error))
    elif isinstance(error, (commands.CommandOnCooldown, app_commands.CommandOnCooldown)):
        details = (error.cooldown.rate, error.cooldown.per, error.retry_after, getattr(error, 'type', None), str(error))
    elif hasattr(error, 'original'):
        details = (describe(error.original),)
    else:
        details = ()
    return (type(error), *details)


def exactly(one, other) -> bool:
    """Whether values are equal and have the same types, also inside of tuples. For == alone, 1 is True."""
    return one == other and repr(one) == repr(other)


WHO: contextvars.ContextVar[Any] = contextvars.ContextVar('who', default=None)  # the task or message a callback is for


class StepLoop(FakeClockLoop):
    """An event loop that does not run by itself. The walk picks whose callback is next.

    A stock loop runs them in the order they were added. The models allow every order.
    """

    def ready(self):
        return [handle._context.get(WHO) for handle in self._ready if not handle._cancelled]

    def run(self, who) -> List[Any]:
        """Run the callbacks of one task until it has none, and return the callbacks."""
        ran = []
        while True:
            handle = next((h for h in self._ready if not h._cancelled and h._context.get(WHO) == who), None)
            if handle is None:
                return ran
            self._ready.remove(handle)
            ran.append(handle._callback)
            handle._run()

    def enter(self):
        asyncio._set_running_loop(self)

    def leave(self):
        asyncio._set_running_loop(None)


class ByHand(Application):
    """An application whose events the walk hands to the bot itself, in the middle of one of its steps.

    The walk decides which callback of the loop is next, and whose it is. No connection can do that: the library reads a
    connection in a task of its own, at a time that the loop chooses, and that task then starts all commands. So `hand_over`
    calls what the library's reader calls. The events are those that the fake gateway has for the connection.

    A walk repeats a few events very often. The fakes make each of them once. `repeat` only changes its ID and time.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.connection = self.gateway.connect()
        self.last = '', ''  # the last event of the connection, as (name, JSON)
        self.publishing = True  # whether the bot gets the events
        self.events: Dict[Any, Tuple[str, str]] = {}  # see `repeat`

    async def log_in(self):
        await self.bot._async_setup_hook()
        self.connection.out.clear()
        self.connection.hello = True
        # Nobody tells the bot about messages from before, so it does not know them
        self.old = {user: self.message('hello', user) for user in self.members}
        properties = dict(os='', browser='', device='')
        login = dict(token=self.gateway.token, intents=self.bot.intents.value, properties=properties)
        self.connection.receive(json.dumps(dict(op=2, d=login)))
        self.hand_over()
        await self.bot.wait_until_ready()
        await settle()

    def publish(self, name, data):
        self.gateway.publish(name, data)
        self.hand_over()

    def dispatch(self, name, data):
        self.gateway.dispatch(name, dict(data, guild_id=str(GUILD)))
        self.hand_over()

    def hand_over(self):
        while self.connection.out:
            event = self.connection.out.pop(0)
            self.last = event['t'], json.dumps(event['d'])
            if self.publishing:
                self.bot._connection.parsers[event['t']](event['d'])

    def edit_old(self, content, user):
        self.edit(self.old[user], content)

    def create_channel(self, channel, category):
        self.channels[channel]['parent_id'] = str(category)
        self.dispatch('CHANNEL_CREATE', self.channels[channel])

    def create_thread(self, channel):
        self.dispatch('THREAD_CREATE', self.threads[channel])

    def repeat(self, act, *args, **kwargs):
        """Do what `act` does, one of the methods of Application. Returns the ID of the event."""
        key = (act.__name__, args, *kwargs.items())
        if key not in self.events:
            self.publishing = False
            act(*args, **kwargs)
            self.publishing = True
            self.events[key] = self.last
        name, text = self.events[key]
        data = json.loads(text)
        if act.__name__ in ('message', 'slash', 'edit_old'):
            self.renew(data, self.world.now(), edited=act.__name__ == 'edit_old')
        self.bot._connection.parsers[name](data)
        return data['id']

    def message_data(self, content, user, *, at=None, edited=False):
        key = 'message_data', content, user
        if key not in self.events:
            self.events[key] = '', json.dumps(super().message_data(content, user))
        return self.renew(json.loads(self.events[key][1]), self.world.now() if at is None else NOW + at, edited=edited)

    def renew(self, data, at, *, edited=False):
        """Let something happen at another time. A message that is edited then was sent 500 seconds before."""
        sent = at - 500 if edited else at
        data['id'] = self.world.ids(sent)
        if 'timestamp' in data:
            data['timestamp'] = timestamp(sent).isoformat()
        if edited:
            data['edited_timestamp'] = timestamp(at).isoformat()
        return data


class Gates:
    """Where user code waits for the walk."""

    def __init__(self, loop):
        self.loop = loop
        self.at: Dict[Any, Tuple[str, asyncio.Future]] = {}
        self.tasks: Dict[Any, asyncio.Task] = {}
        self.errors: Dict[Any, List[Any]] = collections.defaultdict(list)  # see `describe`; what the user heard of

    async def stop(self, stage):
        who = WHO.get()
        future = self.loop.create_future()
        self.at[who] = (stage, future)
        self.tasks[who] = asyncio.current_task()  # type: ignore
        try:
            return await future
        finally:
            del self.at[who]

    def open(self, who, outcome):
        self.at[who][1].set_result(outcome)

    def raised(self, who):
        """The error that ended a task. Nobody but asyncio hears about one of a slash command that crashed."""
        task = self.tasks[who]
        if not task.done() or task.cancelled() or task.exception() is None:
            return []
        return [describe(task.exception())]


def act(outcome):
    if outcome == 'error':
        raise commands.CommandError
    if outcome == 'crash':
        raise Crash


def by_message(ctx):
    """The key of a cooldown that nobody shares."""
    return ctx.message.id


class OneContext(commands.Context):
    """One Context for all invocations of a bot by message, like in a bot that calls `command.invoke(ctx)` twice.

    Each invocation has its own public attributes, such as `message` and `args`. So all that they share is the object, and
    what the library stores there for itself.
    """

    def __init__(self):
        self._mine: Dict[Any, Dict[str, Any]] = {}

    def begin(self, ctx):
        self._mine[WHO.get()] = {name: value for name, value in vars(ctx).items() if name[0] != '_'}
        for name, value in vars(ctx).items():
            if name[0] == '_':
                self.__dict__.setdefault(name, value)


def _own_attribute(name):
    def get(self):
        return self._mine[WHO.get()][name]

    def set(self, value):
        self._mine[WHO.get()][name] = value

    return property(get, set)


for _name in (
    'message bot args kwargs prefix command view invoked_with invoked_parents invoked_subcommand subcommand_passed '
    'command_failed current_parameter current_argument interaction'
).split():
    setattr(OneContext, _name, _own_attribute(_name))
for _name in ('author', 'guild', 'channel'):
    # Context remembers these after their first use
    setattr(OneContext, _name, property(operator.attrgetter('message.' + _name)))


def suspended(task):
    """The frames of a suspended task, from the outermost to the one that waits."""
    found = []
    coroutine = task.get_coro()
    while isinstance(coroutine, types.CoroutineType):
        found.append(coroutine.cr_frame)
        coroutine = coroutine.cr_await
    return found


SEM_ACQUIRE = cooldowns._Semaphore.acquire.__code__


# What the walk does next
class Move(NamedTuple):
    kind: str  # 'arrive', 'run' or the outcome of a gate
    who: int
    use: Optional[Tuple[int, int]] = None
    route: Optional[str] = None
    give_up: bool = False  # the override of prepare turns a cancellation into a CommandError


# What the model leaves out, for each task: its route, whether its callback has started, and, in the after hook of a slash
# command, whether the error handler is next
Hidden = Tuple[Tuple[Optional[str], bool, bool], ...]


class Plan(NamedTuple):
    steps: Tuple[Tuple[str, int, str], ...]  # model steps: action, task, where it goes
    reports: Any  # the error that the user hears about, or None. A type stands for an error without details


REFUSED = commands.MaxConcurrencyReached
# How ext.commands wraps an error of the callback that is not a CommandError
CRASHED = commands.CommandInvokeError, (Crash,)
SLASH_CRASHED = commands.HybridCommandError, (app_commands.CommandInvokeError, (Crash,))
AT_CHECKS = {
    'ok': None,
    'false': commands.CheckFailure,
    'error': commands.CommandError,
    'crash': Crash,
    'gone': discord.ClientException,  # the key cannot be computed
}
AT_PREP = {
    'ok': None,
    'bad': commands.BadArgument,
    'cooldown': (commands.CommandOnCooldown, 1, 1.0, 1.0, by_message, 'You are on cooldown. Try again in 1.00s'),
    'error': commands.CommandError,
    'crash': Crash,
}
AT_CODE = {'ok': None, 'error': commands.CommandError, 'crash': Crash}


def moves(state, hidden: Hidden, uses, routes) -> List[Move]:
    """Everything that Discord, user code and the event loop can do next.

    The kinds of code that can go on are read off the state: a gate can be opened with each of its outcomes, a task that
    waits can be cancelled, one that is ready can run, and an idle one can get another command.
    """
    result = []
    for who, (pc, (_, started, _)) in enumerate(zip(state.pc, hidden)):
        if pc == 'idle':
            result += [Move('arrive', who, use, route) for use in uses for route in routes]
        elif pc == 'waiting':
            result.append(Move('cancel', who))
        elif pc == 'cancelled':
            result += [Move('run', who, give_up=give_up) for give_up in (False, True)]
        else:
            outcomes = {'checks': AT_CHECKS, 'prep': AT_PREP}.get(pc, AT_CODE)
            result += [Move('run' if pc == 'woken' else outcome, who) for outcome in (['ok'] if pc == 'woken' else outcomes)]
            if pc == 'body' and not state.freed[who]:
                result.append(Move('release', who))
            inside_prepare = pc in ('checks', 'prep', 'woken') or pc == 'body' and not started
            result += [Move('cancel', who, give_up=give_up) for give_up in ((False, True) if inside_prepare else (False,))]
    return result


def plan(state, hidden: Hidden, move: Move, full: bool) -> Plan:
    """The steps of the model that stand for a move, and what the user is told.

    An empty list of steps means that the model does not see the move.
    """
    who, kind = move.who, move.kind
    pc = state.pc[who]
    route, started, failing = hidden[who]
    text = (move.route or route) == 'text'

    def failed(action, error, *, handled=True):
        # A text invocation ends. A slash one first waits for the error handler, but only if there is a CommandError.
        # Otherwise it goes through the state that the model has for the handler without stopping there.
        if text:
            return Plan(((action, who, 'idle'),), error)
        steps = ((action, who, 'errFree'),)
        return Plan(steps if handled else (*steps, ('ErrorHandled', who, 'idle')), error)

    if kind == 'arrive':
        return Plan((('Arrive', who, 'checks'),), None)
    cancelled = {'handled': move.give_up, 'error': GaveUp if move.give_up else None}
    if pc == 'checks':
        if kind == 'cancel':
            return failed('ChecksFail', **cancelled)
        if kind != 'ok':
            return failed('ChecksFail', AT_CHECKS[kind], handled=kind in ('false', 'error'))
        if not full:
            return Plan((('TryAcquire', who, 'prep'),), None)
        if state.wait:
            return Plan((('TryAcquire', who, 'waiting'),), None)
        return failed('TryAcquire', REFUSED)
    if pc == 'waiting':
        return Plan((('CancelWaiting', who, 'cancelled'),), None)
    if pc == 'cancelled':
        return failed('CancelledRuns', **cancelled)
    if pc == 'woken':
        return failed('WokenCancelled', **cancelled) if kind == 'cancel' else Plan((('WokenRuns', who, 'prep'),), None)
    if pc == 'prep':
        if kind == 'cancel':
            return failed('PrepFails', **cancelled)
        return (
            Plan((('PrepDone', who, 'body'),), None)
            if kind == 'ok'
            else failed('PrepFails', AT_PREP[kind], handled=kind != 'crash')
        )
    if kind == 'release':
        return Plan((('OwnRelease', who, pc),), None)
    if pc == 'body' and not started:
        if kind == 'ok':
            return Plan((), None)
        if kind == 'cancel':
            return failed('OverrideFails', **cancelled)
        return failed('OverrideFails', AT_CODE[kind], handled=kind == 'error')
    if pc == 'body':
        return Plan((('BodyEnds', who, 'after'),), None)
    if pc == 'after':
        # Only a CommandError gets to the error handler, and one of the hook replaces the one of the callback
        handled = not text and (kind == 'error' or kind == 'ok' and failing)
        return Plan((('AfterDone', who, 'errFree' if handled else 'idle'),), None)
    assert pc == 'errFree'
    return Plan((('ErrorHandled', who, 'idle'),), None)


class Limits:
    """Real bots, and the users that invoke their command. Each bot has an instance of the same cog.

    `above` puts max_concurrency above the command decorator instead of below it. `kind` is 'command' for a hybrid
    command, 'hybrid group' for a hybrid group that is invoked itself, or 'group' for a group with the default options.
    That one has no slash route. With `direct`, the override of prepare does not call the one of the library. It does the
    same itself, and gets the slot from the limiter. So in the model, all that it does with the slot belongs to `body`.
    With `one_context`, all invocations by message have the same Context. With `share`, another command has the same limiter.
    """

    KEYS = (20, 21, 24, 25, 26)  # categories. There is always one that no model has, so a key can change to it

    def __init__(
        self,
        tasks,
        instances,
        keys,
        limit,
        wait,
        *,
        above=False,
        kind='command',
        direct=False,
        one_context=False,
        share=False,
    ):
        self.direct = direct
        self.one_context, self.share = one_context, share
        # The gates in user code that runs with the slot. What the converter does before is part of the library's prepare
        self.own_code = ('override', 'callback', *(('prep',) if direct else ()))
        self.limit, self.wait = limit, wait
        self.loop = StepLoop()
        self.loop.set_exception_handler(lambda loop, context: None)  # see `ended`
        self.gates = Gates(self.loop)
        self.kind = kind
        self.possible_routes = ('text',) if kind == 'group' else ('text', 'slash')
        self.routes: Dict[int, str] = {}
        self.arrived: Dict[int, Tuple[int, int]] = {}
        self.give_up: Dict[int, bool] = {}
        self.later: Dict[int, str] = {}  # how the code after the converter goes on
        self.before: Dict[int, str] = {}  # the last gate before the current one
        self.nest = False  # invoke another command at the next gate, with the same context
        self.nested = self.forgotten = self.nested_alone = 0
        self.globally: Dict[int, bool] = {}  # whether the check that stops is a global one
        self.arrivals = 0
        self.alone: Any = None  # the Context of a command that another one invoked for the same message
        self.ending = ''  # how that one ends
        self.freed: set = set()  # tasks whose user code released the slot
        self.spare = False  # user code also releases slots that it does not have
        self.spared: collections.Counter = collections.Counter()  # when it did
        self.queued: set = set()  # tasks that were cancelled while they waited
        self.helper_can_run = False  # there is a free slot for the command that shares the limiter
        self.would_be_refused = False  # there is none for another invocation of the command
        self.same_key = False  # the channel of who releases still has the category from when the slot was acquired
        self.helped = 0
        self.categories: Dict[Tuple[int, int], Optional[int]] = {}  # of the channel of each user, for each bot
        self.faults: List[str] = []  # what user code noticed
        self.tasks = tasks
        self.discord = World()
        cog = self._cog(limit, wait, above)
        self.apps = [self._bot(number, tasks) for number in range(instances)]
        self.bots = [app.bot for app in self.apps]
        self.loop.enter()
        try:
            for app in self.apps:
                finish(app.bot.add_cog(cog()))
                app.register()
        finally:
            self.loop.leave()
        self.commands = [bot.get_command('work') for bot in self.bots]
        self.keys = keys
        self.uses = tuple(itertools.product(range(instances), range(keys)))

    # The user's side

    def _bot(self, number, tasks):
        walk = self

        class Bot(commands.Bot):
            one: Optional[OneContext] = None

            async def on_error(self, event, *args, **kwargs):
                walk.gates.errors[WHO.get()].append(describe(sys.exc_info()[1]))

            async def on_command_error(self, ctx, error):
                pass  # the cog has a handler

            async def get_context(self, origin, /, **kwargs):  # type: ignore
                ctx = await super().get_context(origin, **kwargs)
                if not walk.one_context or not isinstance(origin, discord.Message):
                    return ctx
                if self.one is None:
                    self.one = OneContext()
                self.one.begin(ctx)
                return self.one

        # Each user writes in a thread of their own. Its category is the key, so it can change or be missing
        channels = (self.KEYS[0],) * tasks
        app = ByHand(Bot(**BOT), 900 + number, self.discord, categories=self.KEYS, channels=channels)
        app.bot.add_check(self.check_once, call_once=True)
        self.loop.run_until_complete(app.log_in())
        return app

    def set_key(self, instance, who, category):
        """Move the channel of a user, or delete it. Then a thread cannot say its category."""
        self.categories[instance, who] = category
        app = self.apps[instance]
        exists = app.bot.get_channel(int(app.channels[who]['id'])) is not None
        if category is None:
            app.repeat(app.delete_channel, who)
        elif exists:
            app.repeat(app.move_channel, who, category)
        else:
            app.repeat(app.create_channel, who, category)
            app.repeat(app.create_thread, who)

    def _cog(self, limit, wait, above):
        walk, gates = self, self.gates

        async def stop(stage):
            try:
                return await gates.stop(stage)
            finally:
                if stage != 'handler':
                    walk.before[WHO.get()] = stage

        async def call(method, ctx):
            answer = await method(ctx)
            if answer is not None:
                walk.faults.append(f'{method.__name__} returned {answer}')

        async def pause(stage, ctx):
            # The code of the user releases the slot itself, and goes on
            while True:
                outcome = await stop(stage)
                if outcome != 'release':
                    return outcome
                walk.freed.add(WHO.get())
                source = ctx
                if not walk.spare and walk.same_key and not walk.one_context:
                    walk.spared['release with a copy of the message'] += 1
                    source = copy.copy(ctx.message)
                await call(ctx.command._max_concurrency.release, source)
                await release_nothing(ctx)

        def message_of(ctx, content, user):
            # Of somebody who has no task
            data = walk.apps[walk.bots.index(ctx.bot)].message_data(content, user)
            return discord.Message(state=ctx._state, channel=ctx.channel, data=data)

        async def release_nothing(ctx, when='with a slot given back'):
            # Who has no slot (anymore) gives none back. With one Context, the library cannot know whose is meant
            if walk.spare and not walk.one_context:
                walk.spared[f'release {when}'] += 1
                await release_from_another(ctx)
                await call(ctx.command._max_concurrency.release, ctx)

        async def release_from_another(ctx):
            # Command.update can replace the limiter before. Then somebody else has the slot of the new one
            command, old, options = ctx.command, ctx.command._max_concurrency, ctx.command.__original_kwargs__
            try:
                old.get_key(ctx)
            except discord.ClientException:
                return  # nobody can use the command in this channel anymore
            new = commands.MaxConcurrency(limit, per=commands.BucketType.category, wait=wait)
            command.update(max_concurrency=new)
            if command._max_concurrency is new:
                walk.spared['release after an update'] += 1
                await call(new.acquire, message_of(ctx, '!work 1', 19))
                await call(new.release, ctx)
                if [sem.value for sem in new._mapping.values()] != [limit - 1]:
                    walk.faults.append('the slot of somebody else is free')
                command.update(max_concurrency=old)
            command.__original_kwargs__ = options

        async def nested(ctx):
            # Another command with the same context. The caller restores what the inner one writes there
            if walk.nest:
                walk.nest = False
                walk.nested += 1
                saved = ctx.command, ctx.args, ctx.kwargs, ctx.invoked_subcommand, ctx.subcommand_passed
                inner = ctx.bot.get_command('inner')
                await inner.invoke(ctx)
                # Code of a user can use a limiter too
                await call(inner._max_concurrency.acquire, ctx)
                await call(inner._max_concurrency.release, ctx)
                if walk.share and walk.helper_can_run:
                    walk.helped += 1
                    await ctx.bot.get_command('helper').invoke(ctx)
                ctx.command, ctx.args, ctx.kwargs, ctx.invoked_subcommand, ctx.subcommand_passed = saved
                await nested_alone(ctx)
                if walk.nested_alone % 4 == 0:
                    where = ('by hand', 'in a limiter', 'after the checks')[walk.nested_alone // 4 % 3]
                    asyncio.ensure_future(late_slot(ctx, where))

        async def nested_alone(ctx):
            # The same with a Context of its own. If it fails, its error handler releases, although it never got a slot
            endings = ['a failed global check', 'a failed check']
            if walk.would_be_refused:
                endings.append('a refusal')
            if walk.share and walk.helper_can_run:
                endings.append('success')
            walk.ending = endings[walk.nested_alone % len(endings)]
            walk.nested_alone += 1
            walk.spared[f'own context, {walk.ending}'] += 1
            walk.alone = await commands.Bot.get_context(ctx.bot, ctx.message)
            walk.alone.command = ctx.bot.get_command('helper' if walk.ending == 'success' else 'work')
            try:
                await ctx.bot.invoke(walk.alone)
            finally:
                walk.alone = None

        async def late_slot(ctx, where):
            # User code can shield acquire. Then a slot can come when the invocation that asked for it is over. If it
            # shields all of prepare, the invocation can end in a check, and the task asks for the slot after that
            class Shielded(commands.MaxConcurrency):
                async def acquire(self, message):
                    await asyncio.shield(super().acquire(message))

            class ByHand(commands.Command):
                async def prepare(self, ctx):
                    ctx.command = self
                    await asyncio.shield(limiter.acquire(ctx))

            class AfterChecks(commands.Command):
                async def prepare(self, ctx):
                    await asyncio.shield(super().prepare(ctx))

            async def nothing(ctx):
                pass

            async def slow(ctx):
                await checked.wait()
                return True

            async def turns():
                for _ in range(6):
                    await asyncio.sleep(0)

            kinds = {
                'by hand': (commands.MaxConcurrency, ByHand),
                'in a limiter': (Shielded, commands.Command),
                'after the checks': (commands.MaxConcurrency, AfterChecks),
            }
            checked = asyncio.Event()
            limiter = kinds[where][0](1, per=commands.BucketType.default, wait=True)
            command = kinds[where][1](nothing, max_concurrency=limiter)
            if where == 'after the checks':
                command.add_check(slow)
            first, second = (message_of(ctx, '!late', user) for user in (19, 20))
            await limiter.acquire(first)
            invocation = asyncio.ensure_future(command.invoke(await commands.Bot.get_context(ctx.bot, second)))
            await turns()
            invocation.cancel()
            await turns()
            checked.set()
            await turns()
            if [len(sem._waiters) for sem in limiter._mapping.values()] != [1]:
                walk.faults.append('nobody waits for the slot anymore')
            await limiter.release(first)
            await turns()
            walk.spared[f'late slot, {where}'] += 1
            if not invocation.cancelled() or limiter._mapping:
                walk.faults.append('nobody gives back a slot that came after the end of its invocation')

        def forget(ctx):
            # A command that waits for something nobody refers to is garbage. Python can collect it at any time, and then
            # its code after the wait runs here, in the context of this task
            if walk.nest:
                walk.nest = False
                walk.forgotten += 1
                saved = ctx.command, ctx.args, ctx.kwargs, ctx.invoked_subcommand, ctx.subcommand_passed
                coroutine = ctx.bot.get_command('forgotten').invoke(ctx)
                context = contextvars.Context()
                context.run(WHO.set, WHO.get())
                context.run(coroutine.send, None)
                coroutine.close()
                ctx.command, ctx.args, ctx.kwargs, ctx.invoked_subcommand, ctx.subcommand_passed = saved

        class Argument(commands.Converter):
            async def convert(self, ctx, argument):
                outcome = await pause('prep', ctx)
                if outcome == 'bad':
                    raise commands.BadArgument
                await nested(ctx)
                walk.later[WHO.get()] = outcome
                return argument

        async def decide(ctx):
            outcome = await stop('checks')
            await nested(ctx)
            act(outcome)
            return outcome != 'false'

        async def check(ctx):
            if ctx is walk.alone:
                return walk.ending != 'a failed check'
            return walk.globally[WHO.get()] or await decide(ctx)

        async def check_once(ctx):
            # For a message, this one runs before the command knows of it
            if ctx is walk.alone:
                return walk.ending != 'a failed global check'
            if not walk.globally[WHO.get()]:
                return True
            try:
                return await decide(ctx)
            except asyncio.CancelledError:
                if walk.give_up[WHO.get()]:
                    raise GaveUp from None
                raise

        self.check_once = check_once

        def cooldown(ctx):
            if walk.later[WHO.get()] != 'cooldown':
                return None
            at = ctx.message.created_at.timestamp()
            used = commands.Cooldown(1, 1)
            used.update_rate_limit(at)
            return used

        async def prepare(command, ctx):
            ctx.command = command
            if not await command.can_run(ctx):
                raise commands.CheckFailure
            await call(command._max_concurrency.acquire, ctx)
            await command._parse_arguments(ctx)
            command._prepare_cooldowns(ctx)
            await command.call_before_hooks(ctx)

        class Override:
            async def prepare(self, ctx):
                forget(ctx)
                try:
                    if walk.direct:
                        await prepare(self, ctx)
                    else:
                        await super().prepare(ctx)  # type: ignore
                    if not walk.direct:
                        outcome = await pause('override', ctx)
                        await nested(ctx)
                        act(outcome)
                except asyncio.CancelledError:
                    if walk.give_up[WHO.get()]:
                        raise GaveUp from None
                    raise

        class LimitedCommand(Override, commands.HybridCommand):
            pass

        class LimitedHybridGroup(Override, commands.HybridGroup):
            pass

        class LimitedGroup(Override, commands.Group):
            pass

        shared = commands.MaxConcurrency(limit, per=commands.BucketType.category, wait=wait)

        def decorate(work):
            limiter = commands.max_concurrency(limit, commands.BucketType.category, wait=wait)
            work.__annotations__['argument'] = Argument
            work = commands.dynamic_cooldown(cooldown, type=by_message)(work)
            options: Dict[str, Any] = dict(name='work', cooldown_after_parsing=True, checks=[check])
            if self.share:
                options['max_concurrency'] = shared
            elif not above:
                work = limiter(work)
            command: Any
            if self.kind == 'group':
                command = LimitedGroup(work, **options)
            elif self.kind == 'hybrid group':
                command = LimitedHybridGroup(work, fallback='run', **options)  # type: ignore
            else:
                command = LimitedCommand(work, **options)  # type: ignore
            return limiter(command) if above else command

        class Limited(commands.Cog):
            @decorate
            async def work(self, ctx, argument):
                outcome = await pause('callback', ctx)
                await nested(ctx)
                act(outcome)

            @commands.command()
            @commands.max_concurrency(1, commands.BucketType.user)
            async def inner(self, ctx):
                pass

            @commands.command()
            @commands.max_concurrency(1, commands.BucketType.user)
            async def forgotten(self, ctx):
                await walk.loop.create_future()

            @commands.command(max_concurrency=shared)
            async def helper(self, ctx):
                pass

            async def cog_before_invoke(self, ctx):
                if ctx.command.name == 'work':
                    act(walk.later[WHO.get()])

            async def cog_after_invoke(self, ctx):
                if ctx.command.name == 'work':
                    await release_nothing(ctx)
                    act(await stop('after'))

            async def cog_command_error(self, ctx, error):
                if ctx is walk.alone:
                    expected = REFUSED if walk.ending == 'a refusal' else commands.CheckFailure
                    if type(error) is not expected:
                        walk.faults.append(f'{walk.ending} is reported as {error!r}')
                    await call(ctx.command._max_concurrency.release, ctx)
                    return
                gates.errors[WHO.get()].append(describe(error))
                who = WHO.get()
                when = 'with a slot given back'
                if isinstance(error, commands.MaxConcurrencyReached):
                    when = 'after a refusal'
                elif who in walk.queued:
                    when = 'after waiting'
                elif walk.before[who] in walk.own_code:
                    when = 'after a failed override'
                elif walk.before[who] == 'checks':
                    when = 'after a failed global check' if walk.globally[who] else 'after failed checks'
                await release_nothing(ctx, when)
                if ctx.interaction is not None:
                    act(await stop('handler'))

        return Limited

    # Moves

    def told(self, error) -> List[Any]:
        """What `play` returns if the user is told of an error of a Plan."""
        if error is REFUSED:
            times = 'time' if self.limit == 1 else 'times'
            text = f'Too many people are using this command. It can only be used {self.limit} {times} per category concurrently.'
            return [(REFUSED, self.limit, commands.BucketType.category, text)]
        return [] if error is None else [error if isinstance(error, tuple) else (error,)]

    def play(self, move: Move) -> List[Any]:
        """Make a move, and return the errors that the library reported, as `describe` returns them."""
        self.loop.enter()
        try:
            who, kind = move.who, move.kind
            self.give_up[who] = move.give_up
            self.gates.errors[who] = []
            if kind == 'arrive':
                self._arrive(who, move.use, move.route)
            elif kind == 'cancel':
                waiting = self.where(who)[0] == 'waiting'
                self.gates.tasks[who].cancel()
                if waiting:
                    self.queued.add(who)
                    return []  # that alone is a step of the model
            elif kind == 'gone':
                self.set_key(self.arrived[who][0], who, None)
                self.gates.open(who, 'ok')
            elif kind != 'run':
                self.gates.open(who, kind)
            ran = self.loop.run(who)
            # One stretch of code between two awaits that suspend, not more
            own = [callback for callback in ran if getattr(callback, '__self__', None) is self.gates.tasks[who]]
            if len(own) != 1:
                raise Mismatch(f'{move} ran {len(own)} stretches of code')
            return self.gates.errors[who] + self.gates.raised(who)
        finally:
            self.loop.leave()

    def _arrive(self, who, use, route):
        instance, key = use
        self.set_key(instance, who, self.KEYS[key])
        self.arrived[who], self.routes[who] = use, route
        self.freed.discard(who)
        self.queued.discard(who)
        self.arrivals += 1
        self.globally[who] = self.arrivals % 3 == 0
        self.discord.seconds += 2  # the cooldown of the step before is over
        self.discord.ids.used.clear()  # that time does not come again
        app = self.apps[instance]
        token = WHO.set(who)
        try:
            if route == 'text':
                app.repeat(app.message, '!work 1', who + 1, channel=who, thread=True)
            else:
                name = 'work run' if self.kind == 'hybrid group' else 'work'
                app.repeat(app.slash, name, who + 1, channel=who, thread=True, argument='1')
        finally:
            WHO.reset(token)

    def update(self):
        """Command.update, which the model does not see."""
        self.loop.enter()
        try:
            for command in self.commands:
                command.update(help='new')
        finally:
            self.loop.leave()

    # What the library's state is

    def frames(self, who):
        return {frame.f_code: frame for frame in suspended(self.gates.tasks[who])}

    def where(self, who):
        """Where a task is, as (pc or gate, its frames if it waits for a slot)."""
        task = self.gates.tasks.get(who)
        if task is None or task.done():
            return 'idle', {}
        gate = self.gates.at.get(who)
        if gate is not None:
            if task._fut_waiter is not gate[1]:
                raise Mismatch(f'task {who} waits for something else than its gate')
            return gate[0], {}
        frames = self.frames(who)
        if SEM_ACQUIRE not in frames:
            raise Mismatch(f'task {who} is suspended in {list(frames)[-1]}')
        future = frames[SEM_ACQUIRE].f_locals['future']
        if not future.done():
            if task._fut_waiter is not future:
                raise Mismatch(f'task {who} waits for something else than its future')
            return 'waiting', frames
        return ('cancelled' if future.cancelled() else 'woken'), frames

    def _holds(self, who, gate):
        """Whether an invocation should have a slot, by where its user code is. This does not ask the library."""
        if who in self.freed:
            return False
        return gate == 'prep' or gate in self.own_code

    def project(self):
        """The state of the library as a state of the model, and which tasks are inside of their callback."""
        limiters = [command._max_concurrency for command in self.commands]
        if None in limiters:
            raise Mismatch('a command has no limiter')
        for limiter in limiters:
            if not exactly(
                (limiter.number, limiter.wait, limiter.per), (self.limit, self.wait, commands.BucketType.category)
            ):
                raise Mismatch(f'{limiter} is not the one of the decorator')
        if self.share and any(
            bot.get_command('helper')._max_concurrency is not bot.get_command('work')._max_concurrency for bot in self.bots
        ):
            raise Mismatch('the commands do not share their limiter anymore')
        if self.faults:
            raise Mismatch(', '.join(self.faults))
        pcs: List[str] = []
        uses: List[Optional[Tuple[int, int]]] = []
        sems: List[Optional[int]] = []
        started, owners, objects = [], {}, {}
        for who in range(self.tasks):
            pc, frames = self.where(who)
            sem = use = None
            if pc != 'idle':
                use = self.arrived[who]
                if pc in ('waiting', 'woken', 'cancelled'):
                    local = frames[SEM_ACQUIRE].f_locals
                    sem = local['self']
                    owners[id(local['future'])] = who
                elif self._holds(who, pc):
                    sem = limiters[use[0]]._mapping.get(self.KEYS[use[1]])
                    if sem is None:
                        raise Mismatch(f'task {who} has a slot of {use}, which has no entry')
                if pc == 'handler':
                    pc = 'errFree'
            started.append(pc == 'callback')
            pcs.append('body' if pc in ('override', 'callback') or self.direct and pc == 'prep' else pc)
            uses.append(use)
            sems.append(None if sem is None else id(sem))
            objects[id(sem)] = sem
        mapping = []
        for limiter in limiters:
            if not limiter._mapping.keys() <= set(self.KEYS[: self.keys]):
                raise Mismatch(f'keys that nobody used: {limiter._mapping}')
            for key in self.KEYS[: self.keys]:
                sem = limiter._mapping.get(key)
                mapping.append(None if sem is None else id(sem))
                objects[id(sem)] = sem
        contents = {
            name: sem and (sem.value, tuple(owners.get(id(future)) for future in sem._waiters))
            for name, sem in objects.items()
        }
        freed = tuple(who in self.freed and pc == 'body' for who, pc in enumerate(pcs))
        named = graph.number_semaphores(sems, mapping, contents)
        state = graph.Concurrency(self.limit, self.wait, tuple(pcs), tuple(uses), *named, freed)
        return state, tuple(started)

    def check_idle(self, state):
        """Nothing can happen by itself, except that a woken or cancelled waiter goes on."""
        ready = sorted(self.loop.ready(), key=repr)
        expected = [who for who, pc in enumerate(state.pc) if pc in ('woken', 'cancelled')]
        if ready != expected or self.loop._scheduled:
            raise Mismatch(f'callbacks of {ready} are ready instead of {expected}, timers: {self.loop._scheduled}')
        alive = {self.gates.tasks[who] for who, pc in enumerate(state.pc) if pc != 'idle'}
        if asyncio.all_tasks(self.loop) != alive:
            raise Mismatch(f'other tasks exist: {asyncio.all_tasks(self.loop) - alive}')
        for bot in self.bots:
            if any(bot.get_command(name)._max_concurrency._mapping for name in ('inner', 'forgotten')):
                raise Mismatch('the nested command left something behind')

    def close(self):
        for who, task in self.gates.tasks.items():
            self.give_up[who] = False
            task.cancel()
        self.loop.enter()
        try:
            while self.loop.ready():
                for who in set(self.loop.ready()):
                    self.loop.run(who)
        finally:
            self.loop.leave()
        self.loop.close()


class ConcurrencyTour:
    """Walks one part of a graph of CommandConcurrency: one limit and one value of wait.

    A place is a state of the model together with what the model leaves out: the route of each invocation, and whether
    its callback has started. With `every_place`, each move is made in each place. Otherwise the walk is done when it
    has taken each step of the graph.
    """

    PATIENCE = 4  # only a matter of speed

    def __init__(self, model, initial, *, every_place, **options):
        self.model, self.every_place = model, every_place
        start = model.states[initial]
        self.world = Limits(len(start.pc), *self._sizes(model), start.limit, start.wait, **options)
        nobody: Hidden = ((None, False, False),) * len(start.pc)
        self.place = (initial, nobody)
        self.known: Dict[Any, List[Tuple[Move, Tuple[int, ...], Any]]] = {}
        self.left: Dict[Any, List[int]] = {}  # place -> numbers of the moves that may still have to be made
        self.far: Dict[Any, int] = collections.defaultdict(int)  # see `next`
        self.searched: List[int] = []
        self.seen: set = set()  # places
        self.taken: set = set()  # see `all_steps`
        self.counts: collections.Counter = collections.Counter()
        self.history: collections.deque = collections.deque(maxlen=40)
        self.turn = 0
        self.due: Dict[int, Any] = {}  # errors of callbacks, which the user hears about after the hooks

    @staticmethod
    def _sizes(model):
        uses = {use for state in model.states for use in state.use if use}
        return len({instance for instance, _ in uses}), len({key for _, key in uses})

    def follow(self, number, steps, use):
        """The states of the model on the way. There has to be exactly one step of the model for each part of a plan."""
        way = [number]
        for action, who, goal in steps:
            targets = [
                target
                for target in self.model.steps[number].get((action, who), ())
                if self.model.states[target].pc[who] == goal and (use is None or self.model.states[target].use[who] == use)
            ]
            if len(targets) != 1:
                raise Mismatch(
                    f'the model has {len(targets)} steps {action}({who}) to {goal} from {self.model.states[number]}'
                )
            number = targets[0]
            way.append(number)
        return tuple(way)

    def plan(self, place, move):
        number, hidden = place
        state = self.model.states[number]
        entry = None
        if state.use[move.who] is not None:
            entry = state.mapping[self.world.uses.index(state.use[move.who])]
        result = plan(state, hidden, move, full=entry is not None and state.sems[entry][0] == 0)
        if self.world.direct and result.steps and result.steps[-1][2] == 'prep':
            # What such an override does with its slot is not the library's part of prepare
            return Plan((*result.steps, ('PrepDone', move.who, 'body')), result.reports)
        return result

    def options(self, place):
        """All moves in a place, each with the states of the model on the way and the place it leads to."""
        if place not in self.known:
            number, hidden = place
            found = []
            for move in moves(self.model.states[number], hidden, self.world.uses, self.world.possible_routes):
                steps = self.plan(place, move).steps
                way = self.follow(number, steps, move.use)
                pc = self.model.states[way[-1]].pc[move.who]
                route, started, _ = hidden[move.who]
                failing = pc == 'after' and route == 'slash' and move.kind in ('error', 'crash')
                mine = (move.route or route, pc == 'body' and (started or not steps), failing)
                if pc == 'idle':
                    mine = (None, False, False)
                after = hidden[: move.who] + (mine,) + hidden[move.who + 1 :]
                found.append(
                    (
                        move,
                        tuple((a, action, who, b) for (action, who, _), a, b in zip(steps, way, way[1:])),
                        (way[-1], after),
                    )
                )
            self._check_complete(number, hidden, found)
            self.known[place] = found
        return self.known[place]

    def _check_complete(self, number, hidden, found):
        """Every step of the model in this state is one of the moves, or needs another route or place in the code."""
        reached = {edges[0] for _, edges, _ in found if edges}
        for (action, who), targets in self.model.steps[number].items():
            route, started, _ = hidden[who]
            for target in targets:
                goal = self.model.states[target].pc[who]
                other_route = (
                    goal == 'errFree'
                    and route == 'text'
                    or (route == 'slash' and goal == 'idle' and action not in ('ErrorHandled', 'AfterDone'))
                )
                other_code = action == ('OverrideFails' if started else 'BodyEnds')
                if (number, action, who, target) not in reached and not (other_route or other_code):
                    raise Mismatch(f'nothing does {action}({who}) in {self.model.states[number]}')

    def wanted(self, place) -> Optional[int]:
        """A move that is still to be made here, as its number. What was made stays made."""
        options = self.options(place)
        left = self.left.get(place)
        if left is None:
            left = self.left[place] = list(range(len(options)))
        while left:
            if self.every_place or any(edge not in self.taken for edge in options[left[-1]][1]):
                return left[-1]
            left.pop()
        return None

    def next(self) -> Optional[int]:
        """The next move, as its number: one that is still to be made, or one that leads closer to one. None at the end.

        `far` is how many moves away the next such place is at least. Going to the neighbor where it is smallest gets
        there in the end. That is cheap while there is much to do. If it takes long, a search finds the shortest way.
        """
        n = self.wanted(self.place)
        if n is not None:
            self.searched = []
            return n
        if self.searched:
            return self.searched.pop()
        options = self.options(self.place)
        self.turn += 1
        least = min(self.far[target] for _, _, target in options)
        self.far[self.place] = least + 1
        if least > self.PATIENCE:
            way = self.search()
            if way is None:
                return None
            self.searched = way
            return self.searched.pop()
        best = [n for n, (_, _, target) in enumerate(options) if self.far[target] == least]
        return best[self.turn % len(best)]

    def search(self) -> Optional[List[int]]:
        """The shortest way to a place with something left to do, as numbers of moves, last one first.

        This is A* with `far`, which grows with each search. What is left to do only gets less, so it stays a lower bound.
        """
        came: Dict[Any, Any] = {self.place: None}
        distance = {self.place: 0}
        done = []
        order = itertools.count()  # among equals, the one that is the furthest from here, and then the first one
        todo = [(self.far[self.place], 0, next(order), self.place)]
        while todo:
            _, made, _, place = heapq.heappop(todo)
            if -made > distance[place]:
                continue  # a shorter way there was found since
            if self.wanted(place) is not None:
                for other in done:
                    self.far[other] = max(self.far[other], distance[place] - distance[other])
                way = []
                while came[place] is not None:
                    place, n = came[place]
                    way.append(n)
                return way
            done.append(place)
            after = distance[place] + 1
            for n, (_, _, target) in enumerate(self.options(place)):
                if after < distance.get(target, math.inf):
                    came[target], distance[target] = (place, n), after
                    heapq.heappush(todo, (after + self.far[target], -after, next(order), target))
        return None

    def compare(self, number, hidden, what):
        state, started = self.world.project()
        if not exactly(state, self.model.states[number]):
            raise Mismatch(f'after {what}\nlibrary {state}\nmodel   {self.model.states[number]}')
        if started != tuple(callback for _, callback, _ in hidden):
            raise Mismatch(f'after {what}, these are in their callback: {started}')
        self.world.check_idle(state)

    def step(self, n):
        """Make a move with the library, and compare."""
        place = self.place
        move, edges, target = self.options(place)[n]
        plan = self.plan(place, move)
        self.history.append((move, [edge[1] for edge in edges]))
        self.turn += 1
        world, pc = self.world, self.model.states[place[0]].pc[move.who]
        world.nest, world.spare = self.turn % 3 == 0, self.turn % 2 == 0
        free = None if move.kind == 'gone' else self._has_free_slot(place[0], move.who)
        world.helper_can_run, world.would_be_refused = free is True, free is False and not world.wait
        use = self.model.states[place[0]].use[move.who]
        world.same_key = use is not None and world.categories[use[0], move.who] == world.KEYS[use[1]]
        errors = world.play(move)
        world.nest = world.spare = False
        self.counts.update(
            {'nested invocations': world.nested, 'helpers': world.helped, **world.spared}, forgotten=world.forgotten
        )
        world.nested = world.helped = world.forgotten = 0
        world.spared.clear()
        self.counts['steps'] += 1
        self.compare(*target, move)
        expected = world.told(self._reports(move, pc, place, plan))
        if not exactly(errors, expected):
            raise Mismatch(f'after {move} the library reported {errors} instead of {expected}')
        if self.left.get(place) and self.left[place][-1] == n:
            self.left[place].pop()
        self.taken.update(edges)
        self.place = target
        self._hidden_changes(move, pc, target)

    def _has_free_slot(self, number, who) -> Optional[bool]:
        """Whether a command with the same limiter can run now, for the key that the channel of a user has now.

        None if there is no such key.
        """
        world, state = self.world, self.model.states[number]
        if world.arrived.get(who) is None or state.use[who] is None:
            return None
        instance = world.arrived[who][0]
        category = world.categories[instance, who]
        if category is None:
            return None
        use = instance, world.KEYS.index(category)
        entry = state.mapping[world.uses.index(use)] if use in world.uses else None
        return entry is None or state.sems[entry][0] > 0

    def _reports(self, move, pc, place, plan):
        """The error that the user hears about. One of a callback comes after the hooks, unless a hook fails too."""
        route, started, _ = place[1][move.who]
        if move.kind == 'release':
            return None
        if pc == 'body' and started:
            crashed = CRASHED if route == 'text' else SLASH_CRASHED
            self.due[move.who] = crashed if move.kind == 'crash' else AT_CODE.get(move.kind)
            if move.kind == 'cancel' and route == 'text':
                self.due[move.who] = 'cancelled'
        if pc in ('after', 'errFree') and move.kind != 'cancel':
            due = self.due.pop(move.who, None)
            if due == 'cancelled':
                return None  # also if the hook fails. The library logs that
            # The library wraps errors of an error handler like those of a callback, and those of a hook not at all
            return CRASHED if move.kind == 'crash' and pc != 'after' else AT_CODE[move.kind] or due
        if pc == 'after':
            self.due.pop(move.who, None)
        return plan.reports

    def _hidden_changes(self, move, pc, place):
        """Change what the model says makes no difference, and compare again."""
        state = self.model.states[place[0]]
        if pc == 'checks' and state.pc[move.who] in ('prep', 'waiting', 'body'):
            # From now on, computing the key of this invocation gives another key, or raises, or gives the same one
            instance, key = state.use[move.who]
            others = [category for category in self.world.KEYS[:3] if category != self.world.KEYS[key]]
            category = (others[0], None, others[1], self.world.KEYS[key])[self.turn % 4]
            self.world.set_key(instance, move.who, category)
            self.counts['key ' + ('is gone' if category is None else 'changed' if category in others else 'stays')] += 1
            self.compare(*place, f'{move} and a change of its key to {category}')
        if place not in self.seen:
            self.seen.add(place)
            self.world.update()
            self.counts['updates'] += 1
            self.compare(*place, f'{move} and Command.update')

    def run(self, most=None):
        try:
            self.compare(*self.place, 'nothing')
            while most is None or self.counts['steps'] < most:
                n = self.next()
                if n is None:
                    break
                self.step(n)
        except Mismatch as error:
            made = '\n'.join(f'{move} {actions}' for move, actions in self.history)
            raise Mismatch(f'step {self.counts["steps"]}: {error}\nThe last moves were\n{made}') from None
        finally:
            self.world.close()

    def all_steps(self):
        """The states and steps of the graph in this part. A step is (state, action, task, state)."""
        found, todo = set(), {self.place[0]}
        seen = set(todo)
        while todo:
            number = todo.pop()
            for (action, who), targets in self.model.steps[number].items():
                for target in targets:
                    found.add((number, action, who, target))
                    if target not in seen:
                        seen.add(target)
                        todo.add(target)
        return seen, found


class Turns(collections.deque):
    """The queue of a loop. It says when the callback before is done and the next one begins."""

    between: Any = None

    def popleft(self):
        self.between()
        return super().popleft()


class StockOrder:
    """The same commands on an event loop that runs its callbacks in its own order.

    Events come in bursts. Everything in a burst is in the queue of the loop before the library reacts to any of it.
    After each callback, `look` gets the state.
    """

    def __init__(self, world: Limits, look):
        self.world, self.look = world, look
        self.coming: set = set()  # tasks that get another command in this burst
        self.turn = 0
        self.running: Any = None  # whose callback runs

    def possible(self):
        """What can be put in the queue, as (who, kind)."""
        found = []
        for who in range(self.world.tasks):
            pc = self.world.where(who)[0]
            if pc == 'idle':
                if who not in self.coming:
                    found += [(who, 'arrive')] * 12  # as often as those that run get something
                continue
            if pc in ('waiting', 'woken', 'cancelled'):
                found += [(who, 'cancel')] * 12 + [(who, 'key')] * 5
                continue
            found.append((who, 'cancel'))
            outcomes = {'checks': AT_CHECKS, 'prep': AT_PREP}.get(pc, AT_CODE)
            # Most things go well, or not much would ever run
            found += [(who, kind) for kind in (*outcomes, *['ok'] * 12)]
            if pc != 'checks':
                found.append((who, 'key'))
            if self._can_release(who, pc):
                found.append((who, 'release'))
        return found

    def _can_release(self, who, gate):
        """Whether user code runs that has a slot. In `prep` that is the library, unless the override does it all."""
        return self.world._holds(who, gate) and (gate != 'prep' or self.world.direct)

    def put(self, who, kind, number):
        """Put an event in the queue. `number` decides its details.

        Some come a few turns of the loop later. Only those can cancel a waiter that got a slot but did not run yet.
        """
        if kind == 'arrive':
            self.coming.add(who)
        context = contextvars.copy_context()
        context.run(WHO.set, who)
        self.world.loop.call_soon(self._event, who, kind, number, number // 11 % 4, context=context)

    def _event(self, who, kind, number, later):
        if later:
            self.world.loop.call_soon(self._event, who, kind, number, later - 1)
            return
        world, gate = self.world, self.world.gates.at.get(who)
        world.give_up[who] = number % 2 == 0
        world.nest, world.spare = number % 5 == 0, number % 3 == 0
        if kind == 'arrive':
            world._arrive(
                who, world.uses[number % len(world.uses)], world.possible_routes[number // 7 % len(world.possible_routes)]
            )
        elif world.where(who)[0] == 'idle':
            return
        elif kind == 'cancel':
            world.gates.tasks[who].cancel()
        elif kind == 'key':
            if world.where(who)[0] != 'checks':
                world.set_key(world.arrived[who][0], who, (*world.KEYS, None)[number % (len(world.KEYS) + 1)])
        elif gate is not None and not gate[1].done():
            # An event before this one can have changed where the task is
            if kind == 'release':
                if self._can_release(who, gate[0]):
                    world.gates.open(who, kind)
            elif kind in {'checks': AT_CHECKS, 'prep': AT_PREP}.get(gate[0], AT_CODE):
                if kind == 'gone':
                    world.set_key(world.arrived[who][0], who, None)
                world.gates.open(who, 'ok' if kind == 'gone' else kind)

    def run(self):
        """Let the loop run until nothing is left in its queue."""
        loop = self.world.loop
        queue = loop._ready = Turns(loop._ready)
        queue.between = self._between
        loop.enter()
        try:
            while loop._ready:
                loop._run_once()
        finally:
            loop.leave()
            self._between()
            loop._ready = collections.deque()
            self.coming.clear()

    def _between(self):
        self.look(self.running)
        ready = self.world.loop._ready
        self.running = ready[0]._context.get(WHO) if ready else None
        self.turn += 1


# Cooldowns

AT_MESSAGE = ('ok', 'false', 'error', 'crash', 'cancel')  # what can happen at a gate before a message is decided
FAILED_CHECKS = {
    ('ext', 'false'): [(commands.CheckFailure,)],
    ('app', 'false'): [(app_commands.CheckFailure,)],
    ('ext', 'crash'): [(Crash,)],
    ('app', 'crash'): [(Crash,)],
}
QUERIES = ('is_on_cooldown', 'get_cooldown_retry_after')


def vars_of(bucket):
    return bucket.rate, bucket.per, bucket._window, bucket._tokens, bucket._last


class Ask(NamedTuple):
    """The next thing that happens to a cooldown."""

    kind: str  # 'tick', 'send', an outcome of a gate, a query or 'reset_cooldown'
    who: Optional[int] = None
    use: Optional[Tuple[int, int]] = None
    per: Optional[int] = None  # what the factory returns for a message
    at: Optional[int] = None  # when the message of a query was sent


class Decision(NamedTuple):
    accepted: bool
    error: Any = None  # see `describe`


class Cooldowns:
    """Real bots that each have an instance of a cog with one limited command. Users are keys.

    With api 'ext' the cooldown is one of ext.commands, and messages and slash commands take turns. With 'app' it is one
    of app_commands.checks. If `per` is None, the decorator is the one for dynamic cooldowns, and the factory returns
    what the walk chose for the message. `above` puts the decorator of ext.commands above the command decorator. With
    `hybrid` the command of app_commands is the slash half of a hybrid command, and an update builds a new half.
    With `everybody`, all users of ext.commands share a cooldown. The library does not keep that one in the cache.
    """

    def __init__(self, api, instances, keys, rate, per, *, above=False, everybody=False, hybrid=False, tick=20.0):
        self.tick = tick  # seconds
        self.hybrid = hybrid
        self.api, self.rate, self.per, self.above = api, rate, per, above
        self.type = commands.BucketType.default if everybody else commands.BucketType.user
        self.uses = tuple(itertools.product(range(instances), range(keys)))
        self.loop = StepLoop()
        self.loop.set_exception_handler(lambda loop, context: None)
        self.gates = Gates(self.loop)
        self.sources: Dict[Any, Any] = {}  # message -> the discord.Message or Interaction
        self.lengths: Dict[int, int] = {}  # id of a message -> what the factory returns
        self.decisions: Dict[Any, Decision] = {}
        self.asked: List[Any] = []  # messages that the factory was asked about
        self.contexts: Dict[Any, Any] = {}
        self.start = NOW
        self.sent = 0
        self.discord = World()
        self.apps = [self._bot(number) for number in range(instances)]
        self.bots = [app.bot for app in self.apps]
        self.cog = self._cog()
        self.commands: List[Any] = []

    def _bot(self, number):
        walk = self

        class Bot(commands.Bot):
            async def on_error(self, event, *args, **kwargs):
                walk.gates.errors[WHO.get()].append(describe(sys.exc_info()[1]))

            async def on_command_error(self, ctx, error):
                walk._failed(error)

            async def on_raw_message_edit(self, event):
                await self.process_commands(event.message)

        async def on_error(interaction, error):
            walk._failed(error)

        app = ByHand(Bot(**BOT), 900 + number, self.discord)
        app.bot.tree.error(on_error)
        self.loop.run_until_complete(app.log_in())
        return app

    def _failed(self, error):
        if isinstance(error, commands.HybridCommandError):
            error = error.original
        if isinstance(error, (commands.CommandOnCooldown, app_commands.CommandOnCooldown)):
            self._decide(Decision(False, describe(error)))
        else:
            self.gates.errors[WHO.get()].append(describe(error))

    def refused(self, per, retry_after):
        """The decision that a message is refused, for times in ticks."""
        retry_after *= self.tick
        error, kind = commands.CommandOnCooldown, self.type
        if self.api == 'app':
            error, kind = app_commands.CommandOnCooldown, None
        text = f'You are on cooldown. Try again in {retry_after:.2f}s'
        return Decision(False, (error, self.rate, per * self.tick, retry_after, kind, text))

    def _decide(self, decision):
        if WHO.get() in self.decisions:
            raise Mismatch(f'message {WHO.get()} was decided twice')
        self.decisions[WHO.get()] = decision

    def _cog(self):
        walk, gates = self, self.gates

        async def stop(stage, source):
            walk.sources[WHO.get()] = source
            outcome = await gates.stop(stage)
            if outcome == 'error' and walk.api == 'app':
                raise app_commands.AppCommandError
            act(outcome)
            return outcome != 'false'

        def create(source):
            length = walk.lengths[source.id]
            walk.asked.append(WHO.get())
            return commands.Cooldown(walk.rate, length * walk.tick) if length else None

        if self.api == 'ext':
            if self.per is None:
                limiter = commands.dynamic_cooldown(lambda ctx: create(ctx.message), self.type)
            else:
                limiter = commands.cooldown(self.rate, self.per * self.tick, self.type)

            def decorate(work):
                command = commands.hybrid_command(name='work', checks=[lambda ctx: stop('sent', ctx.message)])
                return limiter(command(work)) if self.above else command(limiter(work))

        else:

            async def key(interaction):
                await stop('key', interaction)
                return interaction.user.id

            async def factory(interaction):
                await stop('factory', interaction)
                return create(interaction)

            if self.per is None:
                limiter = app_commands.checks.dynamic_cooldown(factory, key=key)
            else:
                limiter = app_commands.checks.cooldown(self.rate, self.per * self.tick, key=key)

            def decorate(work):
                work = limiter(app_commands.check(lambda interaction: stop('sent', interaction))(work))
                if self.hybrid:
                    return commands.hybrid_command(name='work')(work)
                return app_commands.command(name='work', description='...')(work)

        class Limited(commands.Cog):
            @decorate
            async def work(self, source):
                walk._decide(Decision(True))

        return Limited

    def begin(self, new):
        """Begin a run, with new instances of the cog, or with the old ones long after all of their cooldowns."""
        self.loop.enter()
        try:
            for who in list(self.gates.at):
                self.gates.tasks[who].cancel()
                self.loop.run(who)
            assert not self.loop._ready and not self.gates.at
            self.start += 2000
            self.discord.ids.used.clear()  # no time of the run before comes again
            self.set_time(0, 0)
            if new:
                self.contexts.clear()
                for app in self.apps:
                    if app.bot.cogs:
                        finish(app.bot.remove_cog('Limited'))
                    finish(app.bot.add_cog(self.cog()))
                    if not app.registered():
                        app.register()
                name = 'work'
                self.commands = [
                    bot.get_command(name) if self.api == 'ext' else bot.tree.get_command(name) for bot in self.bots
                ]
            else:
                # The cache is cleaned when somebody uses the command. Nothing may be left of the run before
                for instance in range(len(self.bots)):
                    self.send('cleaner', (instance, 0), 1)
                    self.gates.open('cleaner', 'ok' if self.api == 'app' else 'error')
                    self.loop.run('cleaner')
                    if self.api == 'app':
                        self.gates.open('cleaner', 'error')
                        self.loop.run('cleaner')
                    else:
                        self.commands[instance].reset_cooldown(self.context((instance, 0), 0, 1))
        finally:
            self.loop.leave()
        self.gates.tasks.clear()
        self.gates.errors.clear()
        self.sources.clear()
        self.decisions.clear()
        self.asked.clear()

    def set_time(self, now, skew):
        self.now = now
        self.discord.seconds = self.start - NOW + now * self.tick
        self.discord.ahead = skew * self.tick

    def send(self, who, use, per):
        """Discord sends a message or an interaction. It gets to the first gate."""
        instance, key = use
        self.sent += 1
        app = self.apps[instance]
        token = WHO.set(who)
        try:
            if self.api == 'app' or self.sent % 2:
                id = app.repeat(app.slash, 'work', key + 1)
            elif self.sent % 4:
                id = app.repeat(app.message, '!work', key + 1)
            else:
                id = app.repeat(app.edit_old, '!work', key + 1)
        finally:
            WHO.reset(token)
        self.lengths[int(id)] = per
        self.loop.run(who)

    def context(self, use, at, per):
        """The context of some message that was sent at a time, to ask about its cooldown."""
        where = (use, self.start + at * self.tick)
        if where not in self.contexts:
            instance, key = use
            bot = self.bots[instance]
            edited = len(self.contexts) % 2 == 0
            data = self.apps[instance].message_data('hello', key + 1, at=where[1] - NOW, edited=edited)
            message = discord.Message(state=bot._connection, channel=bot.get_channel(int(data['channel_id'])), data=data)
            if len(self.contexts) > 100:
                self.contexts.clear()
            self.contexts[where] = finish(bot.get_context(message))
        ctx = self.contexts[where]
        self.lengths[ctx.message.id] = per
        return ctx

    def play(self, ask: Ask):
        """Do something, and return what a query answers."""
        self.loop.enter()
        try:
            if ask.kind == 'send':
                self.send(ask.who, ask.use, ask.per)
            elif ask.at is not None:
                assert ask.use is not None
                ctx = self.context(ask.use, ask.at, ask.per)
                before = [(key, bucket, vars_of(bucket)) for key, bucket in self.cache(ask.use[0]).items()]
                answer = getattr(self.commands[ask.use[0]], ask.kind)(ctx)
                after = [(key, bucket, vars_of(bucket)) for key, bucket in self.cache(ask.use[0]).items()]
                if ask.kind in QUERIES and before != after:
                    raise Mismatch(f'{ask} changes the cache from {before} to {after}')
                return answer
            else:
                if ask.kind == 'cancel':
                    self.gates.tasks[ask.who].cancel()
                else:
                    self.gates.open(ask.who, ask.kind)
                self.loop.run(ask.who)
        finally:
            self.loop.leave()

    def update(self):
        if self.api == 'ext':
            for command in self.commands:
                command.update(help='new')
        elif self.hybrid:
            for bot in self.bots:
                # The tree gets a new slash half together with the cog
                cog = finish(bot.remove_cog('Limited'))
                [command] = cog.get_commands()
                command.update(with_app_command=False)
                command.update(with_app_command=True)
                finish(bot.add_cog(cog))
            self.commands = [bot.tree.get_command('work') for bot in self.bots]

    # What the library's state is

    def cache(self, instance) -> Dict[Any, Any]:
        command = self.commands[instance]
        if self.api == 'ext':
            if not command._buckets.valid:
                raise Mismatch('a command has no cooldown')
            return command._buckets._cache
        [predicate] = [check for check in command.checks if '_create_cooldown_decorator' in check.__qualname__]
        # A decorator has state of its own too, for commands outside of cogs
        cells = dict(zip(predicate.__code__.co_freevars, predicate.__closure__))
        shared = cells['get_bucket'].cell_contents.__kwdefaults__['mapping']
        mine = (command._cooldowns or {}).get(predicate, {})
        if mine and shared:
            raise Mismatch('the cooldown is in two places')
        return mine or shared

    def ticks(self, seconds):
        ticks = (seconds - self.start) / self.tick
        if ticks != int(ticks):
            raise Mismatch(f'{seconds} is a time that nobody asked for')
        return int(ticks)

    def length(self, seconds):
        if seconds % self.tick:
            raise Mismatch(f'{seconds} is a length that nobody asked for')
        return int(seconds / self.tick)

    def project(self, messages):
        """(pc, stamp, use, bucket) as in the model."""
        pcs, stamps, uses = [], [], []
        for who in range(messages):
            task, gate = self.gates.tasks.get(who), self.gates.at.get(who)
            stamp = use = None
            if gate is not None:
                pc, source = gate[0], self.sources[who]
                if task is None or task._fut_waiter is not gate[1]:
                    raise Mismatch(f'message {who} waits for something else than its gate')
                user = getattr(source, 'user', None) or source.author
                stamp = self.ticks((getattr(source, 'edited_at', None) or source.created_at).timestamp())
                use = (self.bots.index(source._state._get_client()), user.id - 1)
            elif task is None:
                pc = 'unsent'
            elif task.done():
                pc = 'done'
            else:
                raise Mismatch(f'message {who} is suspended in {list(suspended(task))[-1]}')
            pcs.append(pc)
            stamps.append(stamp)
            uses.append(use)
        buckets = []
        for instance in range(len(self.bots)):
            cache = self.cache(instance)
            users = [key + 1 for i, key in self.uses if i == instance]
            if not cache.keys() <= set(users):
                raise Mismatch(f'keys that nobody used: {cache}')
            for user in users:
                bucket = cache.get(user)
                if bucket is None:
                    buckets.append(None)
                elif bucket._tokens == self.rate:
                    # A reset makes one. Nobody used it, so the next use has to replace it. If it does not,
                    # the length of the next window is wrong
                    buckets.append(None)
                else:
                    if bucket.rate != self.rate:
                        raise Mismatch(f'{bucket} has another rate')
                    # The library stores the time of an older message too, but then the beginning of the window counts
                    last = self.ticks(max(bucket._last, bucket._window))
                    buckets.append((self.ticks(bucket._window), bucket._tokens, last, self.length(bucket.per)))
        if self.loop._ready or self.loop._scheduled:
            raise Mismatch('something happens by itself')
        return tuple(pcs), tuple(stamps), tuple(uses), tuple(buckets)

    def close(self):
        self.begin(new=False)
        self.loop.close()


def finish(coroutine):
    """Run a coroutine that never waits."""
    try:
        coroutine.send(None)
    except StopIteration as done:
        return done.value
    raise AssertionError('it waits')


class CooldownTour:
    """Walks one part of a graph of CommandCooldown: one API, rate and difference of the clocks.

    Time only goes forward, so this is many runs from the beginning. Each takes at least one step of the graph that no
    run before it took, until none is left. Whenever a state is reached for the first time, everything that should
    change nothing there is done as well, such as each query.
    """

    NEW_COG_EVERY = 25  # runs; see Cooldowns.begin

    def __init__(self, model, initial, *, fixed=False, last_time=None, **options):
        self.model, self.initial = model, initial
        start = model.states[initial]
        self.part = self._part()
        self.last_time = max(model.states[n].now for n in self.part)
        self.pers = sorted({per for n in self.part for per in model.states[n].per if per is not None})
        assert not fixed or len(self.pers) == 1
        uses = {use for n in self.part for use in model.states[n].use if use}
        instances, keys = len({i for i, _ in uses}), len({k for _, k in uses})
        self.world = Cooldowns(start.api, instances, keys, start.rate, self.pers[0] if fixed else None, **options)
        self.fixed = fixed
        self.known: Dict[int, List[Tuple[List[Ask], Tuple[Any, ...], int]]] = {}
        self.left: Dict[int, List[int]] = {}
        self.finished: set = set()  # states from which nothing is left
        self.taken: set = set()
        self.counts: collections.Counter = collections.Counter()
        self.history: List[Ask] = []
        self.number = initial

    def _part(self):
        seen, todo = {self.initial}, [self.initial]
        while todo:
            for targets in self.model.steps[todo.pop()].values():
                for target in targets:
                    if target not in seen:
                        seen.add(target)
                        todo.append(target)
        return seen

    def asks(self, state) -> List[Ask]:
        """Everything that Discord and user code can do next. Only the end of time is the model's."""
        result = []
        if state.now < self.last_time:
            result.append(Ask('tick'))
        if 'unsent' in state.pc:
            who = state.pc.index('unsent')
            result += [Ask('send', who, use, per) for use in self.world.uses for per in self.pers]
        for who, pc in enumerate(state.pc):
            if pc in ('sent', 'key', 'factory'):
                result += [Ask(kind, who) for kind in AT_MESSAGE if pc == 'sent' or kind != 'false']
        if state.api == 'ext':
            for n, (kind, use, at) in enumerate(
                itertools.product((*QUERIES, 'reset_cooldown'), self.world.uses, range(state.now + 1))
            ):
                result.append(Ask(kind, None, use, self.pers[n % len(self.pers)], at))
        return result

    def follow(self, number, ask: Ask):
        """The steps of the model that stand for something: ((state, action, message, state), ...)."""
        state = self.model.states[number]

        def step(number, action, who, accept=lambda state: True):
            targets = [t for t in self.model.steps[number].get((action, who), ()) if accept(self.model.states[t])]
            if len(targets) != 1:
                raise Mismatch(f'the model has {len(targets)} steps {action}({who}) for {ask} in {state}')
            return (number, action, who, targets[0])

        if ask.kind == 'tick':
            return (step(number, 'Tick', None),)
        if ask.kind == 'send':
            return (step(number, 'Send', ask.who, lambda new: (new.use[ask.who], new.per[ask.who]) == (ask.use, ask.per)),)
        if ask.kind in QUERIES:
            return ((number, 'Query', None, number),)  # it changes nothing, so the model has no step
        if ask.kind == 'reset_cooldown':

            def is_after(new):
                # Which buckets are removed depends on the time of the message, which the graph does not have
                for n, use in enumerate(self.world.uses):
                    old = state.bucket[n]
                    over = old is not None and use[0] == ask.use[0] and ask.at > old[2] + old[3]
                    gone = use == ask.use
                    if new.bucket[n] != (None if over or gone else old):
                        return False
                    if new.open[n] != ((None,) if gone else state.open[n]):
                        return False
                return True

            return (step(number, 'Reset', None, is_after),)
        if ask.kind != 'ok':
            return (step(number, 'Abort', ask.who),)
        pc = state.pc[ask.who]
        action = {'sent': 'ExtUse' if state.api == 'ext' else 'AppStart', 'key': 'AppKeyKnown', 'factory': 'AppFactoryDone'}
        steps = (step(number, action[pc], ask.who),)
        if self.fixed and pc == 'key' and self.model.states[steps[0][3]].pc[ask.who] == 'factory':
            # Without a factory of the user, nothing is awaited in between
            steps += (step(steps[0][3], 'AppFactoryDone', ask.who),)
        return steps

    def options(self, number):
        """What can happen in a state, as (the ways to do it, the steps of the model, the next state)."""
        if number not in self.known:
            found: Dict[Any, List[Ask]] = {}
            for ask in self.asks(self.model.states[number]):
                found.setdefault(self.follow(number, ask), []).append(ask)
            first = {steps[0] for steps in found}
            for (action, who), targets in self.model.steps[number].items():
                for target in targets:
                    if (number, action, who, target) not in first and not (self.fixed and action == 'AppFactoryDone'):
                        raise Mismatch(f'nothing does {action}({who}) in {self.model.states[number]}')
            self.known[number] = [(asks, steps, steps[-1][3]) for steps, asks in found.items()]
        return self.known[number]

    def expected(self, ask, steps):
        """What the cooldown says: a decision about a message, or the answer to a query. The model has the buckets."""
        old, new = self.model.states[steps[-1][0]], self.model.states[steps[-1][3]]
        action = steps[-1][1]
        if ask.kind == 'tick':
            return None
        if ask.at is not None:
            if ask.kind == 'reset_cooldown':
                return None
            bucket = new.bucket[self.world.uses.index(ask.use)]
            on_cooldown = bucket is not None and ask.at < bucket[0] + bucket[3] and bucket[1] <= 0
            if ask.kind == 'is_on_cooldown':
                return on_cooldown
            return (bucket[3] - (ask.at - bucket[0])) * self.world.tick if on_cooldown else 0.0
        if action == 'Abort' or new.pc[ask.who] != 'done':
            return None
        n = self.world.uses.index(old.use[ask.who])
        bucket = new.bucket[n]
        if bucket is None or action == 'AppFactoryDone' and old.per[ask.who] == 0:
            return Decision(True)
        if bucket[1] >= 0:
            return Decision(True)
        return self.world.refused(bucket[3], bucket[3] - (old.stamp[ask.who] - bucket[0]))

    def asks_factory(self, steps):
        """Whether the message of a step is one that the factory is asked about in this step."""
        old, _, who, _ = steps[-1]
        state, action = self.model.states[old], steps[-1][1]
        if action != 'ExtUse':
            return action == 'AppFactoryDone'
        bucket = state.bucket[self.world.uses.index(state.use[who])]
        return bucket is None or state.stamp[who] >= bucket[0] + bucket[3]

    def compare(self, what):
        state = self.model.states[self.number]
        found = self.world.project(len(state.pc))
        if not exactly(found, (state.pc, state.stamp, state.use, state.bucket)):
            raise Mismatch(f'after {what}\nlibrary {found}\nmodel   {state}')

    def do(self, ask: Ask, steps):
        self.history.append(ask)
        self.counts['steps'] += 1
        self.counts[ask.kind] += 1
        if ask.kind == 'tick':
            self.time += 1
            self.world.set_time(self.time, self.skew)
            answer = None
        else:
            answer = self.world.play(ask)
        self.number = steps[-1][3]
        self.taken.update(steps)
        self.compare(ask)
        if ask.who is not None:
            answer = self.world.decisions.pop(ask.who, None)
            told = self.world.gates.errors.pop(ask.who, []) + self.world.gates.raised(ask.who)
            if not exactly(told, self.told(ask)):
                raise Mismatch(f'after {ask} the user heard of {told} instead of {self.told(ask)}')
            asked = [ask.who] if not self.fixed and self.asks_factory(steps) else []
            if self.world.asked != asked:
                raise Mismatch(f'after {ask} the factory was asked about {self.world.asked} instead of {asked}')
        self.world.asked.clear()
        if not exactly(answer, self.expected(ask, steps)):
            raise Mismatch(f'{ask} gives {answer} instead of {self.expected(ask, steps)}')

    def told(self, ask):
        """The errors that the user hears about, other than that of a cooldown."""
        if ask.kind == 'error':
            return [(app_commands.AppCommandError if self.world.api == 'app' else commands.CommandError,)]
        api = 'ext' if self.world.hybrid else self.world.api
        return FAILED_CHECKS[api, ask.kind] if ask.kind in ('false', 'crash') else []

    def arrive(self, number):
        """What is done once in each state."""
        self.left[number] = [n for n, (_, _, target) in enumerate(self.options(number)) if target != number]
        for asks, steps, target in self.options(number):
            if target == number:
                for ask in asks:
                    self.do(ask, steps)
        self.world.update()
        self.compare('Command.update')

    def run(self, most=None):
        """Make runs until each step is taken, or until there were `most` moves."""
        start = self.model.states[self.initial]
        self.skew = start.skew
        try:
            with wall(self.world.discord.local):
                while self.initial not in self.finished and (most is None or self.counts['steps'] < most):
                    self._run_once()
                    self.counts['runs'] += 1
        except Mismatch as error:
            raise Mismatch(f'run {self.counts["runs"]}: {error}\nThe run was {self.history}') from None
        finally:
            self.world.close()

    def _run_once(self):
        self.world.begin(new=self.counts['runs'] % self.NEW_COG_EVERY == 0)
        self.time, self.number, self.history = 0, self.initial, []
        self.world.set_time(0, self.skew)
        self.compare('nothing')
        way = []
        while True:
            number = self.number
            way.append(number)
            if number not in self.left:
                self.arrive(number)
            left = self.left[number]
            while left and all(step in self.taken for step in self.options(number)[left[-1]][1]):
                left.pop()
            if left:
                n = left[-1]
            else:
                open_ways = [
                    n
                    for n, (_, _, target) in enumerate(self.options(number))
                    if target != number and target not in self.finished
                ]
                if not open_ways:
                    break
                n = open_ways[self.counts['steps'] % len(open_ways)]
            asks, steps, _ = self.options(number)[n]
            self.do(asks[self.counts['steps'] % len(asks)], steps)
        for number in reversed(way):
            left = self.left[number]
            while left and all(step in self.taken for step in self.options(number)[left[-1]][1]):
                left.pop()
            if not left and all(target == number or target in self.finished for _, _, target in self.options(number)):
                self.finished.add(number)

    def all_steps(self):
        return self.part, {
            (number, action, who, target)
            for number in self.part
            for (action, who), targets in self.model.steps[number].items()
            for target in targets
        }


# The walks


class Walk(NamedTuple):
    graph: str
    part: int  # which of the initial states, so which limit and wait, or which API, rate and difference of the clocks
    options: Dict[str, Any]

    def tour(self, model=None):
        model = model or graph.from_file(self.graph)
        initial = model.initial[self.part]
        if isinstance(model.states[0], graph.Cooldown):
            return CooldownTour(model, initial, **self.options)
        return ConcurrencyTour(model, initial, **{'every_place': False, **self.options})

    def __str__(self):
        return '-'.join([self.graph, str(self.part), *(f'{k}={v}'.replace(' ', '-') for k, v in self.options.items())])


# For each kind of graph, what the library is used with. Together, the first ones take every step of a graph.
CONCURRENCY_OPTIONS: Tuple[Dict[str, Any], ...] = (
    {},
    {'above': True, 'kind': 'hybrid group'},
    {'kind': 'group'},
    {'direct': True, 'share': True},
    {'one_context': True, 'share': True},
)
COOLDOWN_OPTIONS: Tuple[Dict[str, Any], ...] = ({}, {'above': True})
FIXED_OPTIONS: Tuple[Dict[str, Any], ...] = ({}, {'above': True, 'fixed': True}, {'fixed': True})


def small_walks() -> List[Walk]:
    """The walks for the graphs that are checked in. Each part of a graph has one that can take all of its steps."""
    group, direct, fixed = {'kind': 'group'}, {'direct': True}, {'above': True, 'fixed': True}
    one = {'one_context': True}
    walks = [Walk('concurrency-queue', 0, {}), Walk('concurrency-queue', 0, group)]
    walks += [Walk('concurrency-keys', part, CONCURRENCY_OPTIONS[part % 2]) for part in range(4)]
    walks += [Walk('concurrency-instances', part, {}) for part in range(4)]
    walks += [Walk('concurrency-keys', 0, one), Walk('concurrency-keys', 1, {**one, **group})]
    walks += [Walk('concurrency-instances', 1, direct), Walk('concurrency-keys', 3, {**direct, 'share': True})]
    walks += [Walk('cooldown-fixed', part, fixed if part == 3 else {}) for part in range(4)]
    walks.append(Walk('cooldown-fixed', 1, {'fixed': True}))
    walks += [Walk('cooldown-keys', 0, {}), Walk('cooldown-dynamic', 0, {}), Walk('cooldown-dynamic', 1, {'above': True})]
    walks += [Walk('cooldown-three', 0, {}), Walk('cooldown-fixed', 0, {'hybrid': True})]
    return walks
