"""Takes real commands through every step of the state graphs of specs/command-update, and compares them after each one.

The graphs come from TLC, see graph.py there. `Real` makes the calls. `Real.state` reads the whole state off the bot, the
command and the command tree, so it does not depend on what the walk did before. `walk` chooses the steps.

What users do comes from tests/fakes. Its commands are those that the bot would send with sync(), and it refuses what
Discord refuses.
"""

from __future__ import annotations

import asyncio
import collections
import importlib.util
import json
import pathlib
from typing import Any, Dict, Iterator, List, Optional, Tuple

import discord
from discord.ext import commands

from fakes import payloads
from fakes.interactions import Interactions

SPEC = pathlib.Path(__file__).resolve().parents[1] / 'specs' / 'command-update'
_module = importlib.util.spec_from_file_location('update_graph', SPEC / 'graph.py')
assert _module and _module.loader
graph = importlib.util.module_from_spec(_module)
_module.loader.exec_module(graph)

APPLICATION, GUILD = 900, 10
NONE = 'none'
NO_HALF = {'name': NONE, 'desc': NONE, 'guild': NONE, 'kids': [], 'own': NONE, 'bound': False}
# Not compared: these only say how the fixed library remembers things. If they were wrong, then a later state would be.
HIDDEN = {'waitName', 'waitGuild', 'wasAdded'}


class Mismatch(AssertionError):
    """The library did something else than the model."""


class Graph:
    def __init__(self, name: str) -> None:
        data = json.loads((SPEC / 'graphs' / f'{name}.graph').read_text(encoding='utf8'))
        self.source: str = data['source']
        self.initial: List[int] = data['initial']
        self.labels: List[Any] = data['labels']
        self.steps: List[List[Tuple[int, int]]] = [[(label, to) for label, to in steps] for steps in data['steps']]
        self.states: List[Dict[str, Any]] = [
            {name: values[i] for name, values, i in zip(data['variables'], data['values'], state)}
            for state in data['states']
        ]
        for state in self.states:
            state['c'] = {key: value for key, value in state['c'].items() if key not in HIDDEN}


def make_check(name: str):
    def check(ctx):
        return True

    check.__name__ = name
    return check


# Where the setting of a command is from: the same name in the model
CHECKS = {name: make_check(name) for name in ('below', 'kwarg', 'newer', 'later')}
LIMITS = {'below': 11, 'kwarg': 12, 'newer': 13, 'later': 14}


def limit(name: str) -> commands.MaxConcurrency:
    return commands.MaxConcurrency(LIMITS[name], per=commands.BucketType.default, wait=False)


class Bot(commands.Bot):
    """Not connected. Errors are written down."""

    def dispatch(self, event_name: str, /, *args: Any, **kwargs: Any) -> None:
        if event_name == 'command_error':
            self.errors.append(args[1])


class Real:
    """The library in an initial state of the model, and the calls that lead to the next states."""

    def __init__(self, start: Dict[str, Any], replaced: bool = False) -> None:
        self.replaced = replaced  # Then the hybrid group of the cog is made again in a class below that with the command
        self.kind, self.place, self.setting = start['kind'], start['place'], start['setting']
        self.other: Any = None
        self.bot = Bot('!', intents=discord.Intents.none(), help_command=None)
        self.bot.errors = []
        self.bot.tree.error(self._tree_error)
        self.bot._connection.user = discord.ClientUser(state=self.bot._connection, data=payloads.user(APPLICATION, bot=True))
        self.group: Any = None  # what the command is added to, if that is not the bot
        self.cog: Any = None
        self.api = Interactions(APPLICATION)
        # The use of the command: what it has done, and what lets it go on
        self.use: Optional[asyncio.Task] = None
        self.via, self.phase, self.opened, self.closed = NONE, 'idle', False, False
        self.gate: Any = None
        self.reached: Any = asyncio.Event()

        hybrid = self.kind.startswith('hybrid')
        if self.place == 'group':
            make_group = commands.hybrid_group if hybrid else commands.group
            self.group = make_group(name='place')(self._callback())
            self.bot.add_command(self.group)
        elif self.place == 'cogsub':
            self.group = self._group_in_cog()
        self.home = self.group or self.bot
        if start['other'] != NONE:
            kwargs = {'with_app_command': False} if self.group and hybrid else {}
            self.other = self.home.command(name=start['other'], **kwargs)(self._callback())
        self.made = start['made']
        self.command = self._make()
        self._own_checks()

    def _own_checks(self) -> None:
        """Without the fix, __init__ makes the command share this list with the decorator below it.

        The model does not have that. test_ext_commands_update.py does.
        """
        self.command.checks = self.command.checks.copy()

    async def _tree_error(self, interaction, error) -> None:
        self.bot.errors.append(error)

    def _callback(self):
        async def callback(ctx): ...

        return callback

    def _group_in_cog(self):
        async def callback(self, ctx): ...

        callback.__qualname__ = 'Place.callback'
        return commands.hybrid_group(name='more')(callback)

    def _make(self):
        made = self.made
        real = self

        async def wait(*args):
            await real._arrive('checks')
            return True

        async def run(value):
            assert value == 'hello'
            await real._arrive('callback')

        if self.place in ('groupcog', 'cogsub'):

            async def callback(self, ctx, value: str):
                assert self is real.cog
                await run(value)

            callback.__qualname__ = 'Place.callback'  # the library looks here for whether it has a self
        else:

            async def callback(ctx, value: str):
                await run(value)

        kwargs: Dict[str, Any] = {'name': made['name'], 'description': made['desc']}
        if made['alias'] != NONE:
            kwargs['aliases'] = [made['alias']]
        if made['fallback'] != NONE:
            kwargs['fallback'] = made['fallback']
        if made['parent']:
            kwargs['parent'] = self.group
        if made['setting'] == 'kwarg':
            kwargs.update(self._setting('kwarg'))
        elif made['setting'] == 'below':
            self._decorate(callback, 'below')
        makers = {
            'command': commands.command,
            'group': commands.group,
            'hybrid': commands.hybrid_command,
            'hybridgroup': commands.hybrid_group,
        }
        # A check of the bot, so that it does not get mixed up with those of the command
        self.bot.add_check(wait)
        command = makers[self.kind](**kwargs)(callback)
        if self.place in ('groupcog', 'cogsub'):

            async def cog_check(cog, ctx):
                assert cog is self.cog
                self.asked += 1
                return True

            attributes = {'command': command, 'cog_check': cog_check}
            if self.group:
                self.group.add_command(command)
                attributes = {'more': self.group, **attributes}
            cls = type('Place', (commands.GroupCog,), attributes, name='place')
            if self.group and self.replaced:
                cls = type('Place', (cls,), {'more': self._group_in_cog()}, name='place')
            self.cog = cls()
            (command,) = self.cog.get_commands()
            if self.group:
                self.home = self.group = command
                (command,) = self.group.commands
            return command
        return command

    def _hooks(self, name: str):
        async def before(*args):
            self.opened = True

        async def after(*args):
            self.closed = True

        before.__name__ = after.__name__ = name
        return before, after

    def _setting(self, name: str) -> Dict[str, Any]:
        """The kwarg for the setting."""
        return {
            'checks': lambda: {'checks': [CHECKS[name]]},
            'limits': lambda: {'max_concurrency': limit(name)},
            'enabled': lambda: {'enabled': name},  # only whether it is true matters
        }[self.setting]()

    def _decorate(self, target: Any, name: str) -> None:
        """The setting as a decorator, below @command if the target is a function, and above it if it is a command."""
        if self.setting == 'checks':
            if name == 'later':
                target.remove_check(CHECKS[name])  # one is enough
            commands.check(CHECKS[name])(target)
        elif self.setting == 'limits':
            commands.max_concurrency(LIMITS[name])(target)
        elif self.setting == 'hooks':
            before, after = self._hooks(name)
            commands.before_invoke(before)(target)
            commands.after_invoke(after)(target)
        else:
            target.enabled = name

    # The steps of the model

    async def do(self, label: Dict[str, Any], to: Dict[str, Any]) -> None:
        await getattr(self, label['op'])(**{key: value for key, value in label.items() if key != 'op'})

    async def Update(self, args: Dict[str, str]) -> None:
        kwargs: Dict[str, Any] = {}
        for key, value in args.items():
            if value == 'keep':
                continue
            if key == 'setting':
                kwargs.update(self._setting(value))
            else:
                name = {'desc': 'description', 'alias': 'aliases', 'guild': 'guild_ids', 'slash': 'with_app_command'}
                values = {
                    'alias': [value],
                    'guild': [GUILD] if value == 'one' else None,
                    'slash': value == 'yes',
                    'fallback': None if value == NONE else value,
                }
                kwargs[name.get(key, key)] = values.get(key, value)
        self.command.update(**kwargs)

    async def Conflict(self, args: Dict[str, str]) -> None:
        try:
            await self.Update(args)
        except commands.CommandRegistrationError:
            return
        raise Mismatch('the update was not refused')

    async def Refuse(self, where: str) -> None:
        wrong = {'early': {'cooldown': 'not a cooldown'}, 'late': {'name': 'Not Valid'}}[where]
        try:
            self.command.update(description='new', **wrong)
        except (TypeError, ValueError):
            self._own_checks()
            return
        raise Mismatch('the update was not refused')

    async def Set(self) -> None:
        self._decorate(self.command, 'later')

    async def AddSub(self, name: str) -> None:
        if self.cog:

            async def callback(self, ctx): ...

            callback.__qualname__ = 'Place.callback'
        else:
            callback = self._callback()
        self.command.command(name=name)(callback)

    async def RemoveSub(self, name: str) -> None:
        assert self.command.remove_command(name)

    async def Add(self) -> None:
        if self.cog:
            await self.bot.add_cog(self.cog)
        else:
            self.home.add_command(self.command)

    async def Remove(self, name: str) -> None:
        assert self.home.remove_command(name) is self.command

    async def RemoveCog(self) -> None:
        await self.bot.remove_cog(self.cog.qualified_name)

    async def _arrive(self, phase: str) -> None:
        self.phase, self.gate = phase, asyncio.Event()
        self.reached.set()
        await self.gate.wait()

    async def _go_on(self) -> None:
        """Until the use waits again, or has ended."""
        self.reached.clear()
        if self.gate:
            self.gate.set()
        await self.reached.wait()
        if self.phase == 'idle':
            await self.use  # raises if it has failed in a way that no error handler gets to see

    async def Start(self, via: str) -> None:
        self.via, self.opened, self.closed, self.asked = via, False, False, 0
        invoke = self._text() if via == 'text' else self._slash()

        async def use():
            try:
                await invoke
            finally:
                self.phase, self.via, self.gate = 'idle', NONE, None
                self.reached.set()

        self.use = asyncio.create_task(use())
        await self._go_on()

    def _names(self) -> Dict[str, Any]:
        """What each name leads to. A group in a cog always has its commands, but the bot only has the group with the cog."""
        return {} if self.place == 'cogsub' and self.bot.get_command('more') is None else self.home.all_commands

    def _key(self) -> str:
        """The name that the command was added by. The home has it before the aliases."""
        return next((name for name, command in self._names().items() if command is self.command), NONE)

    async def _text(self) -> None:
        path = f'place {self._key()}' if self.group else self._key()
        data = self.api.store.write({'content': f'!{path} hello'}, 1_700_000_000, '30', author=payloads.user(1))
        message = discord.Message(state=self.bot._connection, channel=self.bot.get_partial_messageable(30), data=data)
        await self.bot.invoke(await self.bot.get_context(message))

    async def _slash(self) -> None:
        payload = [command.to_dict(self.bot.tree) for command in self.bot.tree.get_commands()]
        status, _, body = self.api.handle('PUT', f'/applications/{APPLICATION}/commands', {}, payload, lambda: 1_700_000_000)
        assert status == 200, body  # Discord accepts the commands
        path = [self._sent()[0]['name']]
        if self.place == 'cogsub':
            path.insert(0, 'more')
        if self.group or self.cog:
            path.insert(0, 'place')
        if self.kind == 'hybridgroup':
            path.append(self._sent()[0]['own'])
        registered = {command['name']: command for command in self.api.commands[None].values()}[path[0]]
        options: List[Any] = [{'name': 'value', 'type': 3, 'value': 'hello'}]
        for depth in range(len(path) - 1, 0, -1):
            options = [{'name': path[depth], 'type': 1 if depth == len(path) - 1 else 2, 'options': options}]
        data = {**{key: registered[key] for key in ('id', 'name', 'type')}, 'options': options}
        event = self.api.deliver(lambda: 1_700_000_000, data=data, user_id=1, channel_id=30)
        await self.bot.tree._call(discord.Interaction(data=event, state=self.bot._connection))

    async def Open(self) -> None:
        await self._go_on()
        assert self.asked == (self.cog is not None)  # the check of the cog

    async def Close(self) -> None:
        await self._go_on()

    # The state of the model

    def _setting_now(self) -> str:
        command = self.command
        if self.setting == 'checks':
            names = [check.__name__ for check in command.checks]
            return next((name for name in ('later', 'newer', 'below', 'kwarg') if name in names), NONE)
        if self.setting == 'limits':
            now = command._max_concurrency
            return NONE if now is None else {number: name for name, number in LIMITS.items()}[now.number]
        if self.setting == 'hooks':
            hooks = {hook and hook.__name__ for hook in (command._before_invoke, command._after_invoke)}
            (hook,) = hooks  # both are kept or none
            return hook or NONE
        return NONE if self.setting == NONE or command.enabled is True else command.enabled

    def _half(self, half: Any) -> Dict[str, Any]:
        if not half:
            return NO_HALF
        children = half.commands if isinstance(half, discord.app_commands.Group) else []
        kids = sorted(child.name for child in children)
        (own,) = [child.name for child in children if getattr(child, 'wrapped', None) is self.command] or [NONE]
        guild = 'one' if half._guild_ids else 'all'
        bound = False
        if self.kind == 'hybrid':
            assert half.binding in (None, self.cog)
            bound = half.binding is not None
            assert half._cooldowns is (self.cog.__discord_app_commands_cooldowns__ if bound else None)
        state = {'name': half.name, 'desc': half.description, 'guild': guild, 'kids': kids, 'own': own, 'bound': bound}
        # What sync() sends says the same
        sent = half.to_dict(self.bot.tree)
        names = sorted(option['name'] for option in sent['options'] if option['type'] in (1, 2))
        assert (sent['name'], sent['description'], names) == (half.name, half.description, kids)
        return state

    def _sent(self) -> Tuple[Dict[str, Any], bool]:
        """The slash command of the command that sync() sends, and whether it is the one that the command has."""
        tree = self.bot.tree
        found = []
        for name in ('a', 'b', 'y', 'z'):
            if self.place == 'cogsub':  # by way of the slash group of the cog, which is what the tree gets
                places = [self.cog.app_command.get_command('more').get_command(name)]
            elif self.group:
                places = [self.group.app_command.get_command(name)] if self.kind.startswith('hybrid') else []
            elif self.cog:
                places = [self.cog.app_command.get_command(name)]
            else:
                places = [tree.get_command(name), tree.get_command(name, guild=discord.Object(GUILD))]
            for place, half in enumerate(places):
                if half and half.wrapped is self.command:
                    assert half.name == name and (self.group or self.cog or bool(half._guild_ids) == bool(place))
                    found.append(half)
        if not found:
            return NO_HALF, False
        (half,) = found
        return self._half(half), half is self.command.app_command

    def state(self) -> Dict[str, Any]:
        command = self.command
        hybrid = self.kind.startswith('hybrid')
        sent, same = self._sent()
        aliases = list(command.aliases)
        assert len(aliases) <= 1 and command.parent in (None, self.group)
        in_tree = self.bot.tree.get_command('place') is not None
        assert not self.cog or in_tree == (self._key() != NONE)  # the slash group of a GroupCog comes and goes with it
        text = {}
        for name in ('a', 'b', 'y', 'z'):
            owner = self._names().get(name)
            text[name] = 'free' if owner is None else 'c' if owner is command else 'other'
            assert owner in (None, command, self.other)
        return {
            'c': {
                'name': 'bad' if command.name == 'Not Valid' else command.name,
                'desc': command.description,
                'alias': aliases[0] if aliases else NONE,
                'fallback': getattr(command, 'fallback', None) or NONE,
                'slash': 'yes' if hybrid and command.with_app_command else 'no',
                'setting': self._setting_now(),
                'subs': sorted(getattr(command, 'all_commands', ())),
                'parent': command.parent is not None,
                'cog': command.cog is not None,
                'half': self._half(command.app_command) if hybrid else NO_HALF,
            },
            'text': text,
            'first': self._key(),
            'sent': sent,
            'same': same,
            'run': {'phase': self.phase, 'via': self.via, 'opened': self.opened and self.phase == 'callback'},
        }

    async def close(self) -> None:
        if self.use:
            self.use.cancel()
            await asyncio.wait([self.use])


def path_to(graph: Graph, start: int, left: List[set]) -> Optional[List[Tuple[int, int]]]:
    """The shortest way to a state that has steps left."""
    came: Dict[int, Tuple[int, int]] = {start: (-1, -1)}
    queue = collections.deque([start])
    while queue:
        state = queue.popleft()
        if left[state]:
            steps = []
            while state != start:
                state, label = came[state][0], came[state][1]
                steps.append((state, label))
            return steps[::-1]
        for label, to in graph.steps[state]:
            if to not in came:
                came[to] = (state, label)
                queue.append(to)
    return None


def tour(graph: Graph) -> Iterator[Tuple[Optional[int], int]]:
    """Every step of the graph as (label, next state). A label that is None begins again at an initial state."""
    left = [set(steps) for steps in graph.steps]
    follow = [dict(steps) for steps in graph.steps]
    for start in graph.initial:
        while True:
            state = start
            way = path_to(graph, state, left)
            if way is None:
                break
            yield None, start
            while way is not None:
                for _, label in way:
                    state = follow[state][label]
                    yield label, state
                while left[state]:
                    label, to = min(left[state])
                    left[state].remove((label, to))
                    state = to
                    yield label, state
                way = path_to(graph, state, left)
    assert not any(left), 'a step can not be reached'


def say(history: List[Any]) -> str:
    return f'after {len(history)} steps, the last ones are ' + '; '.join(map(json.dumps, history[-6:]))


def compare(expected: Dict[str, Any], real: Real, history: List[Any]) -> None:
    state = real.state()
    wrong = {key: (value, expected[key]) for key, value in state.items() if value != expected[key]}
    if wrong:
        lines = [
            f'{key}: the library has {has}\n{" " * len(key)}  the model has   {should}'
            for key, (has, should) in wrong.items()
        ]
        start = {key: expected[key] for key in ('kind', 'place', 'setting', 'other', 'made')}
        raise Mismatch('\n'.join([say(history), f'from {start}', *lines]))


async def walk(graph: Graph, replaced: bool = False) -> int:
    """Take a real command along every step of the graph. Returns how many different steps there were."""
    real: Optional[Real] = None
    history: List[Any] = []
    done = set()
    before = -1
    for label, to in tour(graph):
        expected = graph.states[to]
        if label is None:
            if real:
                await real.close()
            real, history = Real(expected, replaced), []
        else:
            assert real
            history.append(graph.labels[label])
            errors = len(real.bot.errors)
            await real.do(graph.labels[label], expected)
            fails = graph.labels[label]['op'] == 'Open' and expected['run']['phase'] == 'idle'
            if len(real.bot.errors) - errors != fails:
                raise Mismatch(f'{say(history)}: the errors of the use are {real.bot.errors[errors:]}')
            if graph.labels[label]['op'] == 'Close' and real.setting == 'hooks':
                if real.closed != (expected['c']['setting'] != NONE):
                    raise Mismatch(f'{say(history)}: whether the after hook ran is {real.closed}')
            done.add((before, label, to))
        compare(expected, real, history)
        before = to
    if real:
        await real.close()
    return len(done)
